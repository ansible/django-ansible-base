import logging
import subprocess
import sys

from ansible_base.prometheus.instrument import setup_prometheus


def test_setup_warns_when_middleware_missing(settings, caplog):
    middleware_without_prometheus = [m for m in settings.MIDDLEWARE if 'PrometheusMiddleware' not in m]
    settings.MIDDLEWARE = middleware_without_prometheus
    with caplog.at_level(logging.WARNING, logger='ansible_base.prometheus.instrument'):
        setup_prometheus()
    assert any('PrometheusMiddleware' in r.message for r in caplog.records)


def test_setup_no_warning_when_middleware_present(settings, caplog):
    assert 'ansible_base.prometheus.middleware.PrometheusMiddleware' in settings.MIDDLEWARE
    with caplog.at_level(logging.WARNING, logger='ansible_base.prometheus.instrument'):
        setup_prometheus()
    assert not any('PrometheusMiddleware' in r.message for r in caplog.records)


def test_worker_counter_visible_to_scraper(client, monkeypatch, tmp_path):
    monkeypatch.setenv('PROMETHEUS_MULTIPROC_DIR', str(tmp_path))
    subprocess.run(
        [sys.executable, '-c', "from ansible_base.prometheus import counter; counter('worker_jobs_total', 'Jobs').inc(3)"],
        check=True,
    )
    response = client.get('/metrics/')
    assert b'worker_jobs_total 3.0\n' in response.content
