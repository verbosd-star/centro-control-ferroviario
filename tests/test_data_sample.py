"""Generador sintético: determinismo, realismo y señales para la analítica."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from ccf.analytics.anomalies import detect_alerts
from ccf.config import Settings
from ccf.data.cleaning import clean_batch, valid_coords
from ccf.data.sources import sample
from ccf.domain.models import AlertType

NOW = datetime(2026, 12, 18, 11, 20, tzinfo=UTC)     # 12:20 en Madrid


def test_deterministic_for_seed_and_time() -> None:
    a = sample.generate(NOW, seed=7)
    b = sample.generate(NOW, seed=7)
    c = sample.generate(NOW, seed=8)
    assert [t.model_dump() for t in a.trains] == [t.model_dump() for t in b.trains]
    assert [d.model_dump() for d in a.delays] == [d.model_dump() for d in b.delays]
    assert [t.delay_min for t in a.trains] != [t.delay_min for t in c.trains]


def test_realistic_network() -> None:
    batch = sample.generate(NOW)
    names = {s.name for s in batch.stations}
    assert 25 <= len(batch.stations) <= 50
    assert {"Madrid-Puerta de Atocha", "Barcelona-Sants", "Sevilla-Santa Justa", "A Coruña"} <= names
    assert all(valid_coords(s.lat, s.lon) for s in batch.stations)
    assert 40 <= len(batch.trains) <= 200
    assert {t.service_type.value for t in batch.trains} >= {"AVE", "AVANT", "ALVIA", "REGIONAL"}
    assert all(valid_coords(t.lat, t.lon) for t in batch.trains)
    assert len({t.train_id for t in batch.trains}) == len(batch.trains)
    assert all(t.source == "sample" and t.updated_at == NOW for t in batch.trains)


def test_long_tail_delays_and_history() -> None:
    batch = sample.generate(NOW)
    delays = sorted(t.delay_min for t in batch.trains)
    median = delays[len(delays) // 2]
    assert median < 5 and delays[-1] >= 20                          # mayoría puntual, cola larga
    assert len(batch.delays) > 3 * len(batch.trains)                # histórico para z-scores
    oldest = min(d.observed_at for d in batch.delays)
    assert oldest >= NOW - timedelta(minutes=sample.HISTORY_MIN) and oldest < NOW - timedelta(minutes=90)
    assert all(d.observed_at <= NOW for d in batch.delays)


def test_incidents_active_and_affecting_trains() -> None:
    batch = sample.generate(NOW)
    active = [i for i in batch.incidents if i.active]
    assert 2 <= len(active) <= 4
    assert {i.category for i in active} <= {"infraestructura", "meteorologia", "material", "obras"}
    assert all(i.start <= NOW <= i.end for i in active)
    assert any(len(i.affected_services) >= 3 for i in active)
    assert all(not i.active for i in batch.incidents if i not in active)


def test_incident_blocks_change_over_time() -> None:
    gen = sample.SampleGenerator(42)
    ids_now = {i.incident_id for i in gen.incidents_for_block(NOW)}
    ids_later = {i.incident_id for i in gen.incidents_for_block(NOW + timedelta(hours=4))}
    assert ids_now.isdisjoint(ids_later)


def test_trains_move_between_runs() -> None:
    a = {t.train_id: (t.lat, t.lon) for t in sample.generate(NOW).trains}
    b = {t.train_id: (t.lat, t.lon) for t in sample.generate(NOW + timedelta(minutes=5)).trains}
    common = set(a) & set(b)
    assert len(common) > 20
    assert sum(a[k] != b[k] for k in common) > len(common) // 2


def test_sample_triggers_analytics() -> None:
    settings = Settings()
    for hour in (8, 11, 15, 19):
        now = NOW.replace(hour=hour)
        batch = clean_batch(sample.generate(now), now)
        alerts = detect_alerts(batch.trains, batch.delays, [i for i in batch.incidents if i.active], settings,
                               now=now, stations=batch.stations)
        types = {a.type for a in alerts}
        assert AlertType.MULTI_SERVICE_INCIDENT in types
        assert types & {AlertType.ANOMALOUS_DELAY, AlertType.DELAY_PROPAGATION}
        assert AlertType.DATA_STALE not in types
        assert 3 <= len(alerts) <= 40


def test_sample_source_adapter_uses_clock() -> None:
    src = sample.SampleSource(seed=3, clock=lambda: NOW)
    assert src.name == "sample"
    assert src.fetch().meta["generated_at"] == NOW.isoformat()
