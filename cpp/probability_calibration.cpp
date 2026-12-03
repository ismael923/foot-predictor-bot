#include <algorithm>
#include <cmath>
#include <map>
#include <stdexcept>
#include <tuple>
#include <vector>

#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

namespace py = pybind11;

namespace {

struct CalibrationSample {
    double logit;
    int outcome;
};

struct CalibrationModel {
    double intercept = 0.0;
    double slope = 1.0;
    std::size_t count = 0;
    std::size_t wins = 0;
};

double clamp(double value, double lower, double upper) {
    return std::max(lower, std::min(value, upper));
}

double logit(double probability) {
    const double safe_probability = clamp(probability, 1e-6, 1.0 - 1e-6);
    return clamp(
        std::log(safe_probability / (1.0 - safe_probability)),
        -7.0,
        7.0
    );
}

double sigmoid(double value) {
    const double bounded = clamp(value, -30.0, 30.0);
    return 1.0 / (1.0 + std::exp(-bounded));
}

CalibrationModel fit_model(
    const std::vector<CalibrationSample>& samples,
    double regularization
) {
    CalibrationModel model;
    model.count = samples.size();
    for (const auto& sample : samples) {
        model.wins += static_cast<std::size_t>(sample.outcome);
    }

    double intercept = 0.0;
    double slope = 1.0;
    for (int iteration = 0; iteration < 50; ++iteration) {
        double gradient_intercept = -regularization * intercept;
        double gradient_slope = -regularization * (slope - 1.0);
        double hessian_intercept = regularization;
        double hessian_cross = 0.0;
        double hessian_slope = regularization;

        for (const auto& sample : samples) {
            const double probability = sigmoid(
                intercept + slope * sample.logit
            );
            const double variance = probability * (1.0 - probability);
            const double residual =
                static_cast<double>(sample.outcome) - probability;

            gradient_intercept += residual;
            gradient_slope += residual * sample.logit;
            hessian_intercept += variance;
            hessian_cross += variance * sample.logit;
            hessian_slope += variance * sample.logit * sample.logit;
        }

        const double determinant =
            hessian_intercept * hessian_slope
            - hessian_cross * hessian_cross;
        if (determinant <= 1e-12) {
            break;
        }

        const double intercept_delta =
            (gradient_intercept * hessian_slope
             - gradient_slope * hessian_cross)
            / determinant;
        const double slope_delta =
            (gradient_slope * hessian_intercept
             - gradient_intercept * hessian_cross)
            / determinant;
        intercept = clamp(intercept + intercept_delta, -3.0, 3.0);
        slope = clamp(slope + slope_delta, 0.2, 3.0);

        if (std::abs(intercept_delta) + std::abs(slope_delta) < 1e-7) {
            break;
        }
    }

    model.intercept = intercept;
    model.slope = slope;
    return model;
}

}  // namespace

py::dict fit_calibrators(
    const std::vector<std::tuple<int, double, int>>& observations,
    std::size_t minimum_samples,
    std::size_t minimum_per_class,
    double regularization
) {
    if (!std::isfinite(regularization) || regularization <= 0.0) {
        throw std::invalid_argument("regularization must be finite and positive");
    }

    std::map<int, std::vector<CalibrationSample>> grouped;
    for (const auto& observation : observations) {
        const auto [category, probability, outcome] = observation;
        if (!std::isfinite(probability)
            || probability < 0.0
            || probability > 1.0
            || (outcome != 0 && outcome != 1)) {
            continue;
        }
        grouped[category].push_back({logit(probability), outcome});
    }

    py::dict result;
    for (const auto& [category, samples] : grouped) {
        if (samples.size() < minimum_samples) {
            continue;
        }
        const auto wins = static_cast<std::size_t>(std::count_if(
            samples.begin(),
            samples.end(),
            [](const CalibrationSample& sample) { return sample.outcome == 1; }
        ));
        if (wins < minimum_per_class
            || samples.size() - wins < minimum_per_class) {
            continue;
        }

        const auto model = fit_model(samples, regularization);
        py::dict fitted_model;
        fitted_model["intercept"] = model.intercept;
        fitted_model["slope"] = model.slope;
        fitted_model["count"] = model.count;
        fitted_model["wins"] = model.wins;
        result[py::int_(category)] = fitted_model;
    }
    return result;
}

double calibrate_probability(
    double probability,
    double intercept,
    double slope
) {
    if (!std::isfinite(probability)
        || !std::isfinite(intercept)
        || !std::isfinite(slope)) {
        throw std::invalid_argument("calibration inputs must be finite");
    }
    return sigmoid(intercept + slope * logit(probability));
}

PYBIND11_MODULE(_probability_native, module) {
    using namespace pybind11::literals;
    module.def(
        "fit_calibrators",
        &fit_calibrators,
        "observations"_a,
        "minimum_samples"_a = 100,
        "minimum_per_class"_a = 10,
        "regularization"_a = 10.0
    );
    module.def(
        "calibrate_probability",
        &calibrate_probability,
        "probability"_a,
        "intercept"_a,
        "slope"_a
    );
}
