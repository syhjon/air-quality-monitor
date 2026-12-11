import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from air_quality_monitor.application import wind


class WindRecoveryTests(unittest.TestCase):
    def test_catalog_outage_does_not_block_historical_backfill(self):
        archive = Mock()
        archive.catalog_fetched.return_value = None
        archive.job_inputs.return_value = (3600, {7200: (8100, 1)}, {})
        stop = Mock()
        stop.wait.side_effect = [False, None]
        stop.is_set.side_effect = [False, True]
        observations = wind.WindObservations(archive, Mock(side_effect=TimeoutError()), Mock())
        observations.fetch_wind_hour = Mock()
        with patch.object(wind, "WIND_STATUS", {}), patch.object(wind.time, "time", return_value=8100):
            observations.wind_worker(stop)
        observations.fetch_wind_hour.assert_called_once_with(3600)

    def test_rate_limited_catalog_preserves_backoff(self):
        archive = Mock()
        archive.catalog_fetched.return_value = None
        stop = Mock()
        stop.wait.return_value = False
        stop.is_set.side_effect = [False, True]
        error = HTTPError("https://example.com", 429, "rate limited", None, None)
        observations = wind.WindObservations(archive, Mock(side_effect=error), Mock())
        with patch.object(wind, "WIND_STATUS", {}):
            observations.wind_worker(stop)
        stop.wait.assert_called_with(300)
        archive.job_inputs.assert_not_called()

    def test_restarted_worker_revisits_gap_after_persisted_retry_deadline(self):
        archive = Mock()
        archive.job_inputs.return_value = (3600, {7200: (8100, 1)}, {3600: 8101})
        observations = wind.WindObservations(archive, Mock(), Mock())
        self.assertIsNone(observations.choose_wind_job(8100))
        restarted = wind.WindObservations(archive, Mock(), Mock())
        self.assertEqual(restarted.choose_wind_job(8101), 3600)
