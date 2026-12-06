"""Forecast models on synthetic data with a known yearly cycle."""
import math
import unittest
from datetime import date, timedelta
from unittest import mock

from greenbutton import forecast
from greenbutton.rates import is_off_day


def synthetic(days: int, start=date(2024, 6, 1)):
    by_day = {}
    for i in range(days):
        d = start + timedelta(days=i)
        kwh = 30 + 10 * math.cos(2 * math.pi * (d.timetuple().tm_yday - 15) / 365.25) + (4 if is_off_day(d) else 0)
        by_day[d] = [kwh / 24] * 24
    return by_day, sorted(by_day)


class ForecastTests(unittest.TestCase):
    def test_all_models_on_clean_seasonal_data(self):
        by_day, complete = synthetic(800)
        F = forecast.build(by_day, complete)
        models = {m["id"]: m for m in F["models"]}
        self.assertEqual(set(models), {"recent", "snaive", "harmonic", "arima", "sarima", "holt", "ensemble"})
        ens = models["ensemble"]
        self.assertTrue(ens["available"])
        nxt = ens["months"][0]["month"]
        others = [m["months"][0]["kwh"] for m in F["models"] if m["id"] not in ("ensemble", "recent") and m["available"]]
        self.assertAlmostEqual(ens["months"][0]["kwh"], sum(others) / len(others), delta=0.2)
        self.assertEqual(len(ens["backtest"]["errors"]), forecast.BACKTEST_MONTHS)
        self.assertNotIn("_actual", models["sarima"])
        self.assertTrue(all(models[k]["available"] for k in ("recent", "snaive", "harmonic", "arima", "sarima", "holt")))
        self.assertEqual(len(F["backtest_months"]), forecast.BACKTEST_MONTHS)
        for k in ("snaive", "harmonic", "arima", "sarima"):
            self.assertLess(models[k]["backtest"]["mape"], 6, k)           # a clean cycle is easy to follow
            self.assertEqual(len(models[k]["months"]), forecast.HORIZON_MONTHS)
        # winter months are forecast higher than summer months, as in the data
        months = {x["month"][5:]: x["kwh"] / 30 for x in models["harmonic"]["months"]}
        self.assertGreater(months["01"], months["07"] * 1.4)
        self.assertIn(F["best"], models)

    def test_short_history(self):
        by_day, complete = synthetic(200)
        F = forecast.build(by_day, complete)
        models = {m["id"]: m for m in F["models"]}
        self.assertTrue(models["recent"]["available"])
        for k in ("snaive", "harmonic", "arima", "sarima", "holt", "ensemble"):
            self.assertFalse(models[k]["available"], k)
            self.assertIn("Needs", models[k]["reason"])
        self.assertIsNone(forecast.build(*synthetic(30)))

    def test_without_statsmodels(self):
        by_day, complete = synthetic(800)
        with mock.patch.object(forecast, "SARIMAX", None), mock.patch.object(forecast, "ExponentialSmoothing", None):
            models = {m["id"]: m for m in forecast.build(by_day, complete)["models"]}
        self.assertTrue(models["snaive"]["available"] and models["harmonic"]["available"])
        for k in ("arima", "sarima", "holt"):
            self.assertFalse(models[k]["available"])
            self.assertIn("statsmodels", models[k]["reason"])

    def test_projection_uses_sarima(self):
        from greenbutton import analytics, rates
        by_day, complete = synthetic(800)
        book = rates.RateBook.from_config(None)
        P = analytics.project_month(by_day, complete, book)
        self.assertEqual(P["method"], "sarima")
        F = forecast.build(by_day, complete)
        sar = next(m for m in F["models"] if m["id"] == "sarima")
        self.assertAlmostEqual(P["projected_kwh"], sar["current_kwh"], delta=1)
        with mock.patch.object(forecast, "SARIMAX", None):
            self.assertEqual(analytics.project_month(by_day, complete, book)["method"], "recent")


if __name__ == "__main__":
    unittest.main()
