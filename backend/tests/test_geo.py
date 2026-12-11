from app.geo import bbox, haversine_m, vehicle_rank


def test_haversine_known_distance():
    # MG Road to Whitefield Road, Bengaluru: about 15.5 km as the crow flies.
    d = haversine_m(12.9756, 77.6068, 12.9698, 77.7500)
    assert 15_000 < d < 16_000


def test_haversine_zero():
    assert haversine_m(12.9716, 77.5946, 12.9716, 77.5946) == 0


def test_haversine_symmetric():
    a = haversine_m(12.9, 77.5, 13.1, 77.7)
    b = haversine_m(13.1, 77.7, 12.9, 77.5)
    assert abs(a - b) < 1e-6


def test_bbox_contains_circle():
    lat, lon, radius = 12.9716, 77.5946, 5000.0
    min_lat, max_lat, min_lon, max_lon = bbox(lat, lon, radius)
    assert min_lat < lat < max_lat
    assert min_lon < lon < max_lon
    # Every point at the radius must be inside the box.
    for bearing_point in [
        (lat + radius / 111_320, lon),
        (lat - radius / 111_320, lon),
        (lat, lon + radius / (111_320 * 0.974)),
        (lat, lon - radius / (111_320 * 0.974)),
    ]:
        p_lat, p_lon = bearing_point
        assert min_lat <= p_lat <= max_lat
        assert min_lon <= p_lon <= max_lon


def test_vehicle_rank_order():
    assert vehicle_rank("bike") < vehicle_rank("scooter") < vehicle_rank("car")
