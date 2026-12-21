from dataclasses import dataclass


@dataclass(frozen=True)
class SpatialMetadata:
    width: int
    height: int
    crs: str
    transform: tuple[float, float, float, float, float, float]
    resolution: tuple[float, float]
    bounds: tuple[float, float, float, float]


def read_spatial_metadata(dataset) -> SpatialMetadata:
    transform = dataset.transform
    return SpatialMetadata(
        width=dataset.width,
        height=dataset.height,
        crs=dataset.crs.to_string(),
        transform=(
            transform.a,
            transform.b,
            transform.c,
            transform.d,
            transform.e,
            transform.f,
        ),
        resolution=(dataset.res[0], dataset.res[1]),
        bounds=(
            dataset.bounds.left,
            dataset.bounds.bottom,
            dataset.bounds.right,
            dataset.bounds.top,
        ),
    )
