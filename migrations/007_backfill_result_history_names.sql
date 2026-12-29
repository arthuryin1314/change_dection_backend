BEGIN;

DO $$ BEGIN
    IF to_regclass(format('%I.model_library', current_schema())) IS NULL THEN
        RETURN;
    END IF;

    -- 旧分类结果缺少计算时名称快照时，以仍可读的来源名称补齐并冻结。
    IF EXISTS (
        SELECT FROM pg_attribute WHERE attrelid = 'classification_results'::regclass
          AND attname = 'source_model_id' AND NOT attisdropped
    ) THEN
        UPDATE classification_results AS result
        SET source_snapshot = json_build_object(
                'image', json_build_object(
                    'id', result.source_image_id,
                    'name', image.image_name
                ),
                'model', json_build_object(
                    'id', result.source_model_id,
                    'name', model.model_name
                )
            )
        FROM images AS image, model_library AS model
        WHERE result.status = 'SUCCEEDED'
          AND (
              result.source_snapshot IS NULL
              OR result.source_snapshot::jsonb = 'null'::jsonb
          )
          AND result.source_image_id = image.id
          AND result.source_model_id = model.id;
    END IF;

    -- 旧变化结果已经冻结了两期分类快照，因此还需补齐这两份 JSON 的来源名称。
    IF EXISTS (
        SELECT FROM pg_attribute WHERE attrelid = 'change_results'::regclass
          AND attname = 'source_model_id' AND NOT attisdropped
    ) THEN
        UPDATE change_results AS result
        SET before_snapshot = jsonb_set(
                result.before_snapshot::jsonb,
                '{source}',
                jsonb_build_object(
                    'image', jsonb_build_object(
                        'id', result.before_image_id,
                        'name', image.image_name
                    ),
                    'model', jsonb_build_object(
                        'id', result.source_model_id,
                        'name', model.model_name
                    )
                ),
                true
            )::json
        FROM images AS image, model_library AS model
        WHERE result.status = 'SUCCEEDED'
          AND result.before_snapshot IS NOT NULL
          AND result.before_snapshot->>'source' IS NULL
          AND result.before_image_id = image.id
          AND result.source_model_id = model.id;

        UPDATE change_results AS result
        SET after_snapshot = jsonb_set(
                result.after_snapshot::jsonb,
                '{source}',
                jsonb_build_object(
                    'image', jsonb_build_object(
                        'id', result.after_image_id,
                        'name', image.image_name
                    ),
                    'model', jsonb_build_object(
                        'id', result.source_model_id,
                        'name', model.model_name
                    )
                ),
                true
            )::json
        FROM images AS image, model_library AS model
        WHERE result.status = 'SUCCEEDED'
          AND result.after_snapshot IS NOT NULL
          AND result.after_snapshot->>'source' IS NULL
          AND result.after_image_id = image.id
          AND result.source_model_id = model.id;
    END IF;
END $$;

COMMIT;
