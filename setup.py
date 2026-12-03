from setuptools import setup
from pybind11.setup_helpers import Pybind11Extension, build_ext


setup(
    name="terminatai-native",
    version="0.1.0",
    ext_modules=[
        Pybind11Extension(
            "_probability_native",
            ["cpp/probability_calibration.cpp"],
            cxx_std=17,
        )
    ],
    cmdclass={"build_ext": build_ext},
)
