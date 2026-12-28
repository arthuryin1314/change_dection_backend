"""Archive, retire or restore old image boundary attachments in an offline PostgreSQL copy."""

from argparse import ArgumentParser
from collections import Counter
from contextlib import closing
from hashlib import file_digest
import json
import os
from pathlib import Path
from shutil import copyfileobj
import stat
import sys

import psycopg2
from psycopg2 import sql
from psycopg2.extras import RealDictCursor


REPOSITORY = Path(__file__).resolve().parents[1]
ATTACHMENT_EXTENSIONS = {"shp_path": ".shp", "dbf_path": ".dbf", "prj_path": ".prj"}
TABLE_COLUMNS = {
    "id": "integer", "image_id": "integer", "file_prefix": "character varying(255)",
    "shp_path": "text", "dbf_path": "text", "prj_path": "text",
}
PRIMARY_KEY = "PRIMARY KEY (id)"
FOREIGN_KEY = "FOREIGN KEY (image_id) REFERENCES images(id)"
KNOWN_FOREIGN_KEYS = {FOREIGN_KEY: "", FOREIGN_KEY + " ON DELETE CASCADE": " ON DELETE CASCADE"}


def _one(cursor, statement, values=()):
    cursor.execute(statement, values)
    return next(iter(cursor.fetchone().values()))


def _columns(cursor, table):
    cursor.execute("""
        SELECT a.attname, format_type(a.atttypid, a.atttypmod) AS type, a.attnotnull,
               a.attidentity, a.attgenerated, pg_get_expr(d.adbin, d.adrelid) AS default_value
        FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        WHERE a.attrelid = to_regclass(%s) AND a.attnum > 0 AND NOT a.attisdropped
    """, (table,))
    return {row["attname"]: row for row in cursor}


def _indexes(cursor, table, column, method):
    cursor.execute("""
        SELECT idx.relname AS name, am.amname AS method, pg_get_indexdef(i.indexrelid, 0, false) AS definition,
               ns.nspname AS schema_name
        FROM pg_index i
        JOIN pg_class tbl ON tbl.oid = i.indrelid
        JOIN pg_namespace ns ON ns.oid = tbl.relnamespace
        JOIN pg_class idx ON idx.oid = i.indexrelid
        JOIN pg_am am ON am.oid = idx.relam
        WHERE i.indrelid = to_regclass(%s) AND NOT i.indisprimary AND (
            NOT %s OR EXISTS (
                SELECT 1 FROM pg_depend d
                JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
                WHERE d.classid = 'pg_class'::regclass AND d.objid = i.indexrelid
                    AND d.refclassid = 'pg_class'::regclass AND d.refobjid = i.indrelid AND a.attname = %s
            )
        )
    """, (table, table == "images", column))
    names = []
    for row in cursor:
        # Unknown index options or expressions require the operator to inspect the copy.
        cursor_definition = sql.SQL("CREATE INDEX {} ON {} USING {} ({})").format(
            sql.Identifier(row["name"]), sql.Identifier(row["schema_name"], table),
            sql.SQL(method), sql.SQL(column),
        ).as_string(cursor)
        expected = cursor_definition.replace('"', "")
        if row["method"] != method or row["definition"] != expected:
            raise RuntimeError(f"发现需人工核实的旧索引 {row['name']}")
        names.append(row["name"])
    return sorted(names)


def _snapshot(cursor):
    cursor.execute("LOCK TABLE user_info, images IN SHARE ROW EXCLUSIVE MODE")
    has_table = _one(cursor, "SELECT to_regclass('boundary_files') IS NOT NULL")
    geometry = _columns(cursor, "images").get("boundary")
    schema = {"attachment_table": has_table, "geometry_column": geometry is not None}
    attachments, geometries = [], []
    if has_table:
        cursor.execute("LOCK TABLE boundary_files IN ACCESS EXCLUSIVE MODE")
        columns = _columns(cursor, "boundary_files")
        if {name: column["type"] for name, column in columns.items()} != TABLE_COLUMNS or any(
            column["attnotnull"] != (name in {"id", "image_id"}) or column["attidentity"] or column["attgenerated"]
            or column["default_value"] != ("nextval('boundary_files_id_seq'::regclass)" if name == "id" else None)
            for name, column in columns.items()
        ):
            raise RuntimeError("旧表字段与已知结构不符，需人工核实")
        if _one(cursor, """
            SELECT EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = 'boundary_files'::regclass AND NOT tgisinternal)
        """):
            raise RuntimeError("旧表存在需人工核实的触发器")
        cursor.execute("""
            SELECT conname, pg_get_constraintdef(oid) AS definition FROM pg_constraint
            WHERE conrelid = 'boundary_files'::regclass ORDER BY conname
        """)
        constraints = {row["definition"]: row["conname"] for row in cursor}
        foreign_key = set(constraints).intersection(KNOWN_FOREIGN_KEYS)
        if len(constraints) != 2 or PRIMARY_KEY not in constraints or len(foreign_key) != 1:
            raise RuntimeError("旧表约束与已知结构不符，需人工核实")
        schema["constraints"] = constraints
        schema["attachment_indexes"] = _indexes(cursor, "boundary_files", "id", "btree")
        sequence = _one(cursor, "SELECT pg_get_serial_sequence('boundary_files', 'id')")
        expected = _one(cursor, "SELECT current_schema() || '.boundary_files_id_seq'")
        if sequence != expected:
            raise RuntimeError("旧表序列与已知结构不符，需人工核实")
        cursor.execute("SELECT last_value, is_called FROM boundary_files_id_seq")
        schema["sequence"] = dict(cursor.fetchone())
        cursor.execute("""
            SELECT b.id, b.image_id, i.user_id, b.file_prefix, b.shp_path, b.dbf_path, b.prj_path
            FROM boundary_files b LEFT JOIN images i ON i.id = b.image_id ORDER BY b.id
        """)
        attachments = [dict(row) for row in cursor]
    if geometry is not None:
        if geometry["type"] != "geometry(Polygon,4326)" or any(geometry[key] for key in (
            "attnotnull", "attidentity", "attgenerated", "default_value",
        )):
            raise RuntimeError("旧几何列类型与已知结构不符，需人工核实")
        schema["geometry_indexes"] = _indexes(cursor, "images", "boundary", "gist")
        cursor.execute("""
            SELECT id AS image_id, user_id, encode(ST_AsEWKB(boundary), 'hex') AS ewkb
            FROM images WHERE boundary IS NOT NULL ORDER BY id
        """)
        geometries = [dict(row) for row in cursor]
    return {"structure": schema, "attachments": attachments, "geometries": geometries}


def _asset_paths(cursor):
    cursor.execute("SELECT img_path FROM images WHERE img_path IS NOT NULL")
    paths = {Path(row["img_path"]).resolve() for row in cursor}
    if _one(cursor, "SELECT to_regclass('classification_results') IS NOT NULL"):
        cursor.execute("SELECT classes_path, valid_mask_path FROM classification_results")
        paths.update(Path(path).resolve() for row in cursor for path in row.values() if path)
    return paths


def _under(path, parent):
    return path != parent and path.is_relative_to(parent)


def _file_info(path):
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise RuntimeError("不是独立的普通文件")
    with path.open("rb") as stream:
        return {"size": info.st_size, "sha256": file_digest(stream, "sha256").hexdigest()}


def _read_logs():
    for path in sorted([
        *Path("uploads/operations").glob("*.json"),
        *Path("uploads/tmp").glob("*/session.json"),
    ]):
        log = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(log, dict) or not isinstance(log.get("status"), str):
            raise RuntimeError(f"清理或上传日志无法核实：{path}")
        uploaded_cleanup = any(log.get(field) for field in (
            "old_tif_path", "old_layer_name", "old_boundary_paths", "boundary_dir",
        ))
        if (path.parent == Path("uploads/operations") or log["status"] in {"prepared", "completing"}
                or uploaded_cleanup):
            yield path, log


def _log_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        yield from value
        for child in value.values():
            yield from _log_strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _log_strings(child)


def _related_logs(snapshot, targets):
    image_ids = {row["image_id"] for key in ("attachments", "geometries") for row in snapshot[key]}
    owners = {row["user_id"] for key in ("attachments", "geometries") for row in snapshot[key]}
    for journal, log in _read_logs():
        log_targets = {
            Path(value).resolve() for value in _log_strings(log)
            if ("/" in value or "\\" in value) and "\x00" not in value
        }
        image_related = (log.get("image_id") in image_ids or log.get("result_image_id") in image_ids or
                         image_ids.intersection(log.get("image_ids", ())))
        account_related = log.get("kind") == "user_image_delete" and log.get("user_id") in owners
        path_related = any(path == target or _under(path, target) for path in targets for target in log_targets)
        if image_related or account_related or path_related:
            yield f"相关日志未结：{journal}"


def _attachment_references(snapshot):
    return [
        (row["id"], field, Path(raw).absolute(), Path(raw).resolve())
        for row in snapshot["attachments"] for field in ATTACHMENT_EXTENSIONS if (raw := row[field])
    ]


def _valid_attachment_path(field, original, path, root):
    return original == path and _under(path, root) and path.suffix.lower() == ATTACHMENT_EXTENSIONS[field]


def _inventory(cursor, snapshot, root, approved):
    from services.change.storage import artifact_root, snapshot_root
    from services.identification.storage import classification_result_root

    asset_paths = _asset_paths(cursor)
    result_roots = [directory.resolve() for directory in (classification_result_root(), artifact_root(), snapshot_root())]
    references = _attachment_references(snapshot)
    counts = Counter(path for _, _, _, path in references)
    errors = [f"附件 {row['id']} 缺少原影像的账号归属"
              for row in snapshot["attachments"] if row["user_id"] is None]
    errors.extend(f"附件 {row['id']} 缺失三件套路径"
                  for row in snapshot["attachments"] if not all(row[field] for field in ATTACHMENT_EXTENSIONS))
    files = {}
    for attachment_id, field, original, path in references:
        label = f"附件 {attachment_id} {field} {original}"
        if not _valid_attachment_path(field, original, path, root):
            errors.append(f"{label} 位置或归属无法核实")
            continue
        relative = path.relative_to(root).as_posix()
        if relative not in approved:
            errors.append(f"{label} 不在已核对的专用附件清单中")
        elif counts[path] > 1 or path in asset_paths or any(_under(path, parent) for parent in result_roots):
            errors.append(f"{label} 由多条记录共用，或属于原图、成果")
        else:
            try:
                files[relative] = _file_info(path)
            except (OSError, RuntimeError) as error:
                errors.append(f"{label} 缺失或无法读取：{error}")
    errors.extend(_related_logs(snapshot, counts))
    return files, errors


def _verify_manifest_mapping(manifest, root):
    references = _attachment_references(manifest)
    if len(references) != len(manifest["attachments"]) * len(ATTACHMENT_EXTENSIONS) or any(
        not _valid_attachment_path(field, original, path, root) for _, field, original, path in references
    ):
        raise RuntimeError("清单中的附件关联或文件映射无效")
    paths = {path.relative_to(root).as_posix() for _, _, _, path in references}
    if len(paths) != len(references) or paths != manifest["files"].keys():
        raise RuntimeError("清单中的文件映射与附件关联不一致")


def _relative(value):
    path = Path(value)
    if not isinstance(value, str) or path.anchor or ".." in path.parts or not path.parts:
        raise RuntimeError(f"附件位置无效：{value}")
    return path


def _copy_new(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as origin:
        with target.open("xb") as output:
            try:
                copyfileobj(origin, output)
                output.flush()
                os.fsync(output.fileno())
            except BaseException:
                output.close()
                target.unlink()
                raise


def _restore_files(root, archive, files):
    for relative in files:
        source = root / _relative(relative)
        if not source.exists():
            _copy_new(archive / "files" / relative, source)


def _verify_files(root, files, *, allow_absent=False):
    for relative, expected in files.items():
        path = root / _relative(relative)
        if path.resolve() != path:
            raise RuntimeError(f"文件位置已改变：{path}")
        if allow_absent and not path.exists():
            continue
        if _file_info(path) != expected:
            raise RuntimeError(f"文件内容已改变：{path}")


def _restore_structure(cursor, manifest):
    structure = manifest["structure"]
    for row in [*manifest["attachments"], *manifest["geometries"]]:
        owner = _one(cursor, "SELECT max(user_id) FROM images WHERE id = %s", (row["image_id"],))
        if owner is None or owner != row["user_id"]:
            raise RuntimeError(f"影像 {row['image_id']} 的账号归属已改变")
    if structure["geometry_column"]:
        cursor.execute("ALTER TABLE images ADD COLUMN boundary geometry(Polygon,4326)")
        for index in structure["geometry_indexes"]:
            cursor.execute(sql.SQL("CREATE INDEX {} ON images USING gist (boundary)").format(sql.Identifier(index)))
        cursor.executemany("""
            UPDATE images SET boundary = ST_GeomFromEWKB(decode(%(ewkb)s, 'hex')) WHERE id = %(image_id)s
        """, manifest["geometries"])
    if structure["attachment_table"]:
        constraints = structure["constraints"]
        foreign_key = next(definition for definition in KNOWN_FOREIGN_KEYS if definition in constraints)
        cursor.execute(sql.SQL("""
            CREATE TABLE boundary_files (
                id SERIAL CONSTRAINT {} PRIMARY KEY,
                image_id INTEGER NOT NULL CONSTRAINT {} REFERENCES images(id){},
                file_prefix VARCHAR(255), shp_path TEXT, dbf_path TEXT, prj_path TEXT
            )
        """).format(sql.Identifier(constraints[PRIMARY_KEY]), sql.Identifier(constraints[foreign_key]),
                    sql.SQL(KNOWN_FOREIGN_KEYS[foreign_key])))
        for index in structure["attachment_indexes"]:
            cursor.execute(sql.SQL("CREATE INDEX {} ON boundary_files (id)").format(sql.Identifier(index)))
        cursor.executemany("""
            INSERT INTO boundary_files (id, image_id, file_prefix, shp_path, dbf_path, prj_path)
            VALUES (%(id)s, %(image_id)s, %(file_prefix)s, %(shp_path)s, %(dbf_path)s, %(prj_path)s)
        """, manifest["attachments"])
        cursor.execute("SELECT setval('boundary_files_id_seq', %(last_value)s, %(is_called)s)", structure["sequence"])


def _run(connection, args, identity):
    root = args.attachment_root.resolve()
    archive = args.archive.resolve()
    workspace = Path.cwd().resolve()
    live_uploads = (REPOSITORY / "uploads").resolve()
    if (workspace == REPOSITORY or not _under(root, workspace) or root.is_relative_to(live_uploads) or root == archive or
            _under(archive, root) or _under(root, archive)):
        raise RuntimeError("需要独立文件副本，附件目录应在工作目录内，与归档目录分开")
    identity |= {"workspace": str(workspace), "attachment_root": str(root)}
    manifest_path = archive / "manifest.json"
    with connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
        snapshot = _snapshot(cursor)
        if args.command == "archive":
            approved = {str(_relative(line)).replace(os.sep, "/") for line in
                        args.approved_paths.read_text(encoding="utf-8-sig").splitlines() if line.strip()}
            files, errors = _inventory(cursor, snapshot, root, approved)
            if snapshot["geometries"] and not args.include_boundary_geometries:
                errors.append("旧 boundary 列仍有几何值，需人工核对并明确选择归档")
            errors.extend(f"清单中的文件未与可清理记录匹配：{path}" for path in sorted(approved - files.keys()))
            archive.mkdir(parents=True, exist_ok=False)
            for relative in files:
                _copy_new(root / relative, archive / "files" / relative)
            _verify_files(archive / "files", files)
            manifest = {"target": identity, **snapshot, "files": files, "blocked": errors}
            with manifest_path.open("x", encoding="utf-8") as stream:
                json.dump(manifest, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
        else:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if manifest["target"] != identity:
                raise RuntimeError("归档与当前隔离库或文件副本不匹配")
            files = manifest["files"]
            if manifest["blocked"]:
                raise RuntimeError("\n".join(manifest["blocked"]))
            _verify_manifest_mapping(manifest, root)
            _verify_files(archive / "files", files)
            same_snapshot = all(manifest[key] == value for key, value in snapshot.items())
            if args.command == "retire":
                if not same_snapshot:
                    raise RuntimeError("归档后旧表、几何或原关联已变化")
                current_files, errors = _inventory(cursor, snapshot, root, set(files))
                if errors or files != current_files:
                    raise RuntimeError("\n".join(errors) or "归档后原件内容已变化")
                if snapshot["structure"]["attachment_table"]:
                    cursor.execute("DROP TABLE boundary_files")
                if snapshot["structure"]["geometry_column"]:
                    cursor.execute("ALTER TABLE images DROP COLUMN boundary")
                try:
                    for relative in files:
                        (root / relative).unlink()
                except OSError:
                    _restore_files(root, archive, files)
                    raise
            else:
                _verify_files(root, files, allow_absent=True)
                if not same_snapshot:
                    if any(snapshot["structure"].values()):
                        raise RuntimeError("已存在与归档不同的旧结构或关联，需人工核对")
                    _restore_structure(cursor, manifest)
                if any(manifest[key] != value for key, value in _snapshot(cursor).items()):
                    raise RuntimeError("恢复后的旧结构或关联与归档不一致")
                _restore_files(root, archive, files)
                _verify_files(root, files)
    if manifest["blocked"]:
        raise RuntimeError("\n".join(manifest["blocked"]))
    print(f"{args.command} 完成，附件记录 {len(manifest['attachments'])}，文件 {len(files)}，"
          f"非空旧几何 {len(manifest['geometries'])}。")


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("archive", "retire", "restore"))
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--attachment-root", type=Path, default=Path("uploads/shapefiles"))
    parser.add_argument("--approved-paths", type=Path)
    parser.add_argument("--include-boundary-geometries", action="store_true")
    args = parser.parse_args()
    if args.command == "archive" and args.approved_paths is None:
        parser.error("archive 需要 --approved-paths")
    sys.path.insert(0, str(REPOSITORY))
    from tests.support.postgres import require_isolated_postgres, verify_postgres_connection

    try:
        target = require_isolated_postgres(os.environ)
        run_id = os.environ["POSTGRES_INTEGRATION_RUN_ID"]
        dsn = target.set(drivername="postgresql").render_as_string(hide_password=False)
        with closing(psycopg2.connect(dsn, connect_timeout=5)) as connection:
            verify_postgres_connection(connection, target.database, run_id=run_id)
            _run(connection, args, {"database": target.database, "run_id": run_id})
    except (KeyError, OSError, RuntimeError, TypeError, ValueError, psycopg2.Error) as error:
        print(f"旧附件处理未完成：{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
