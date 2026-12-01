# fix_mmcv_ext.py - patch mmcv/utils/ext_loader.py for mmcv-lite (no compiled _ext)
import glob
import importlib.util
import os
import shutil
import site
import sys

OLD = (
    "    def load_ext(name, funcs):\n"
    "        ext = importlib.import_module('mmcv.' + name)\n"
    "        for fun in funcs:\n"
    "            assert hasattr(ext, fun), f'{fun} miss in module {name}'\n"
    "        return ext"
)

NEW = (
    "    def load_ext(name, funcs):\n"
    "        try:\n"
    "            ext = importlib.import_module('mmcv.' + name)\n"
    "        except ModuleNotFoundError:\n"
    "            # mmcv-lite ships no compiled _ext; return a stub module so that\n"
    "            # importing mmcv.ops succeeds. Calling any real op raises below.\n"
    "            import types\n"
    "            ext = types.ModuleType('mmcv.' + name)\n"
    "\n"
    "            def _make_stub(fun_name):\n"
    "                def _stub(*args, **kwargs):\n"
    "                    raise RuntimeError(\n"
    "                        'mmcv op \"%s\" requires mmcv-full (compiled _ext); '\n"
    "                        'mmcv-lite does not provide it.' % fun_name)\n"
    "                return _stub\n"
    "            for fun in funcs:\n"
    "                setattr(ext, fun, _make_stub(fun))\n"
    "            return ext\n"
    "        for fun in funcs:\n"
    "            assert hasattr(ext, fun), f'{fun} miss in module {name}'\n"
    "        return ext"
)


def patch_file(path):
    with open(path, 'r', encoding='utf-8') as f:
        s = f.read()
    if 'ModuleNotFoundError' in s:
        print('  already patched:', path)
        return True
    if OLD not in s:
        print('  !! expected block NOT found in:', path)
        i = s.find('def load_ext')
        if i >= 0:
            print('  ---- current content around load_ext ----')
            print(s[max(0, i - 40):i + 420])
        return False
    bak = path + '.bak'
    if not os.path.exists(bak):
        shutil.copyfile(path, bak)
    with open(path, 'w', encoding='utf-8', newline='\n') as f:
        f.write(s.replace(OLD, NEW, 1))
    cache = os.path.join(os.path.dirname(path), '__pycache__')
    for pyc in glob.glob(os.path.join(cache, 'ext_loader.*.pyc')):
        os.remove(pyc)
    print('  patched OK (backup: ' + bak + '):', path)
    return True


def main():
    spec = importlib.util.find_spec('mmcv.utils.ext_loader')
    if spec is None or not spec.origin:
        sys.exit('ERROR: mmcv not found in this interpreter')
    active = os.path.abspath(spec.origin)
    print('active file (the one Python really loads):', active)

    ok = patch_file(active)

    dirs = list(site.getsitepackages()) + [site.getusersitepackages()]
    for d in dirs:
        cand = os.path.join(d, 'mmcv', 'utils', 'ext_loader.py')
        if os.path.exists(cand) and os.path.abspath(cand) != active:
            print('other copy found:', cand)
            patch_file(cand)

    if not ok:
        sys.exit('PATCH FAILED - see diagnostics above')

    import mmcv.ops
    import mmseg.visualization
    print('VERIFY OK: import mmcv.ops / mmseg.visualization succeeded')


if __name__ == '__main__':
    main()
