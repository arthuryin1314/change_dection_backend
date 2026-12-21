from dataclasses import replace

from services.identification.identity import ResultIdentity


def test_identity_uses_content_and_normalized_inference_not_source_ids():
    identity = ResultIdentity(
        user_id=7,
        image_content_sha256="A" * 64,
        weight_content_sha256="B" * 64,
        inference_parameters={"overlap": 128, "tile_size": 512},
    )
    reordered = ResultIdentity(
        user_id=7,
        image_content_sha256="a" * 64,
        weight_content_sha256="b" * 64,
        inference_parameters={"tile_size": 512, "overlap": 128},
    )
    changed_image = replace(identity, image_content_sha256="c" * 64)
    changed_weight = replace(identity, weight_content_sha256="d" * 64)

    assert identity.sha256() == reordered.sha256()
    assert identity.sha256() != changed_image.sha256()
    assert identity.sha256() != changed_weight.sha256()
