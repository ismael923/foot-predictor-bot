// Noyau natif C++17 haute performance pour ORYX Sport (Terminat-AI) & ORYX Assistance
// Compilation Windows (MinGW g++): g++ -O3 -std=c++17 -shared -o oryx_cpp_engine.dll oryx_cpp_engine.cpp
// Compilation Linux/Docker:        g++ -O3 -std=c++17 -fPIC -shared -o liboryx_cpp_engine.so oryx_cpp_engine.cpp

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <vector>

#ifdef _WIN32
#define ORYX_EXPORT extern "C" __declspec(dllexport)
#else
#define ORYX_EXPORT extern "C" __attribute__((visibility("default")))
#endif

struct DixonColesResult {
    double p_home;
    double p_draw;
    double p_away;
    double p_over15;
    double p_over25;
    double p_under25;
    double p_btts_yes;
    double p_btts_yes_over25;
    int32_t top1_h;
    int32_t top1_a;
    double top1_p;
    int32_t top2_h;
    int32_t top2_a;
    double top2_p;
    int32_t top3_h;
    int32_t top3_a;
    double top3_p;
};

static inline double clamp_val(double x, double lo, double hi) {
    return x < lo ? lo : (x > hi ? hi : x);
}

static inline double sigmoid_fn(double z) {
    if (z >= 35.0) return 1.0 - 1e-15;
    if (z <= -35.0) return 1e-15;
    return 1.0 / (1.0 + std::exp(-z));
}

static inline double logit_fn(double p) {
    double pc = clamp_val(p, 0.015, 0.985);
    return std::log(pc / (1.0 - pc));
}

static inline double leaky_relu_fn(double x) {
    return x > 0.0 ? x : 0.05 * x;
}

static inline double dixon_coles_tau(int x, int y, double l1, double l2, double rho) {
    if (x == 0 && y == 0) return std::max(0.05, 1.0 - l1 * l2 * rho);
    if (x == 0 && y == 1) return std::max(0.05, 1.0 + l1 * rho);
    if (x == 1 && y == 0) return std::max(0.05, 1.0 + l2 * rho);
    if (x == 1 && y == 1) return std::max(0.05, 1.0 - rho);
    return 1.0;
}

ORYX_EXPORT int32_t oryx_cpp_dixon_coles(
    double lambda_home,
    double lambda_away,
    double rho,
    DixonColesResult* out
) {
    if (!out) return -1;
    const double l1 = clamp_val(lambda_home, 0.15, 6.0);
    const double l2 = clamp_val(lambda_away, 0.15, 6.0);
    const double r = clamp_val(rho, -0.18, 0.18);

    constexpr int MAX_G = 10;
    double p1[MAX_G + 1];
    double p2[MAX_G + 1];
    p1[0] = std::exp(-l1);
    p2[0] = std::exp(-l2);
    for (int k = 1; k <= MAX_G; ++k) {
        p1[k] = p1[k - 1] * l1 / static_cast<double>(k);
        p2[k] = p2[k - 1] * l2 / static_cast<double>(k);
    }

    double grid[MAX_G + 1][MAX_G + 1];
    double norm = 0.0;
    for (int i = 0; i <= MAX_G; ++i) {
        for (int j = 0; j <= MAX_G; ++j) {
            double val = p1[i] * p2[j] * dixon_coles_tau(i, j, l1, l2, r);
            grid[i][j] = val;
            norm += val;
        }
    }
    if (norm <= 1e-12) return -2;

    double ph = 0.0, pd = 0.0, pa = 0.0;
    double po15 = 0.0, po25 = 0.0, pbtts = 0.0, pbtts_o25 = 0.0;

    struct ScoreCell {
        int h;
        int a;
        double p;
    };
    ScoreCell top[3] = {{0, 0, -1.0}, {0, 0, -1.0}, {0, 0, -1.0}};

    const double inv_norm = 1.0 / norm;
    for (int i = 0; i <= MAX_G; ++i) {
        for (int j = 0; j <= MAX_G; ++j) {
            const double p = grid[i][j] * inv_norm;
            const int tot = i + j;
            if (i > j) ph += p;
            else if (i == j) pd += p;
            else pa += p;
            if (tot >= 2) po15 += p;
            if (tot >= 3) po25 += p;
            if (i > 0 && j > 0) {
                pbtts += p;
                if (tot >= 3) pbtts_o25 += p;
            }
            if (p > top[2].p) {
                top[2] = {i, j, p};
                if (top[2].p > top[1].p) std::swap(top[2], top[1]);
                if (top[1].p > top[0].p) std::swap(top[1], top[0]);
            }
        }
    }

    out->p_home = ph;
    out->p_draw = pd;
    out->p_away = pa;
    out->p_over15 = po15;
    out->p_over25 = po25;
    out->p_under25 = std::max(0.0, 1.0 - po25);
    out->p_btts_yes = pbtts;
    out->p_btts_yes_over25 = pbtts_o25;
    out->top1_h = top[0].h; out->top1_a = top[0].a; out->top1_p = top[0].p;
    out->top2_h = top[1].h; out->top2_a = top[1].a; out->top2_p = top[1].p;
    out->top3_h = top[2].h; out->top3_a = top[2].a; out->top3_p = top[2].p;
    return 0;
}

// Accélération C++17 de la passe avant Terminat-Net (MLP Résiduel 16 -> 24 -> 12 -> 1)
ORYX_EXPORT double oryx_cpp_mlp_forward(
    const double* x_norm,
    double p_market,
    const double* w1, // 24 * 16
    const double* b1, // 24
    const double* w2, // 12 * 24
    const double* b2, // 12
    const double* w3, // 12
    double b3,
    double res_alpha
) {
    if (!x_norm || !w1 || !b1 || !w2 || !b2 || !w3) return clamp_val(p_market, 0.02, 0.98);
    constexpr int IN_D = 16;
    constexpr int H1_D = 24;
    constexpr int H2_D = 12;

    double a1[H1_D];
    for (int j = 0; j < H1_D; ++j) {
        double s = b1[j];
        const double* row = w1 + j * IN_D;
        for (int i = 0; i < IN_D; ++i) {
            s += row[i] * x_norm[i];
        }
        a1[j] = leaky_relu_fn(s);
    }

    double a2[H2_D];
    for (int k = 0; k < H2_D; ++k) {
        double s = b2[k];
        const double* row = w2 + k * H1_D;
        for (int j = 0; j < H1_D; ++j) {
            s += row[j] * a1[j];
        }
        a2[k] = leaky_relu_fn(s);
    }

    double delta = b3;
    for (int k = 0; k < H2_D; ++k) {
        delta += w3[k] * a2[k];
    }
    delta = 1.4 * std::tanh(delta / 1.4);
    const double logit_out = res_alpha * logit_fn(p_market) + delta;
    return clamp_val(sigmoid_fn(logit_out), 0.02, 0.98);
}

// Optimiseur C++ de portefeuille Kelly fractionnel (plafonné par risque)
ORYX_EXPORT int32_t oryx_cpp_kelly_portfolio(
    const double* probs,
    const double* odds,
    int32_t count,
    double kelly_fraction,
    double max_total_risk,
    double* out_stakes
) {
    if (!probs || !odds || !out_stakes || count <= 0) return -1;
    const double frac = clamp_val(kelly_fraction, 0.05, 1.0);
    const double cap = clamp_val(max_total_risk, 0.01, 0.50);
    double sum_s = 0.0;
    for (int32_t i = 0; i < count; ++i) {
        const double p = clamp_val(probs[i], 0.01, 0.99);
        const double o = odds[i];
        if (o <= 1.01) {
            out_stakes[i] = 0.0;
            continue;
        }
        const double b = o - 1.0;
        const double f = ((b * p) - (1.0 - p)) / b;
        const double s = f > 0.0 ? std::min(0.10, f * frac) : 0.0;
        out_stakes[i] = s;
        sum_s += s;
    }
    if (sum_s > cap && sum_s > 1e-12) {
        const double scale = cap / sum_s;
        for (int32_t i = 0; i < count; ++i) {
            out_stakes[i] *= scale;
        }
    }
    return 0;
}

ORYX_EXPORT double oryx_cpp_benchmark_dc(int32_t iterations) {
    const int32_t n = iterations > 0 ? iterations : 5000;
    DixonColesResult res{};
    double acc = 0.0;
    for (int32_t i = 0; i < n; ++i) {
        const double lh = 1.1 + 0.0001 * (i % 1500);
        const double la = 0.9 + 0.0001 * ((i * 7) % 1200);
        oryx_cpp_dixon_coles(lh, la, -0.06, &res);
        acc += res.p_home + res.p_draw;
    }
    return acc;
}
