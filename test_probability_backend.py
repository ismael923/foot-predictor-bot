import unittest

from probability_backend import (
    calibrate_probability,
    fit_calibrators,
    fit_calibrators_python,
    native_backend_available,
)


class ProbabilityBackendTests(unittest.TestCase):
    def test_fits_a_shrunk_model_only_for_well_supported_categories(self):
        observations = [
            (1, 0.8, index % 2)
            for index in range(200)
        ] + [
            (2, 0.8, index % 2)
            for index in range(20)
        ]

        models = fit_calibrators(observations)

        self.assertIn(1, models)
        self.assertNotIn(2, models)
        self.assertEqual(models[1]["count"], 200)
        self.assertEqual(models[1]["wins"], 100)
        self.assertLess(calibrate_probability(0.8, models[1]), 0.8)

    def test_native_and_python_implementations_are_equivalent(self):
        if not native_backend_available():
            self.skipTest("C++ extension is not built")
        observations = [
            (category, probability, int(index % 5 < category + 1))
            for category in (1, 2)
            for index, probability in enumerate((0.2, 0.35, 0.5, 0.65, 0.8) * 50)
        ]

        native_models = fit_calibrators(observations)
        python_models = fit_calibrators_python(observations)

        self.assertEqual(native_models.keys(), python_models.keys())
        for category in native_models:
            for field in ("count", "wins"):
                self.assertEqual(native_models[category][field], python_models[category][field])
            for field in ("intercept", "slope"):
                self.assertAlmostEqual(
                    native_models[category][field],
                    python_models[category][field],
                    places=12,
                )

    def test_calibration_rejects_invalid_probability(self):
        with self.assertRaises(ValueError):
            calibrate_probability(1.1, {"intercept": 0.0, "slope": 1.0})


if __name__ == "__main__":
    unittest.main()
