"""
Setup script to compile Cython simulation core module

Run with:
    python setup_sim_core.py build_ext --inplace

This will create sim_core.so (or .pyd on Windows) that can be imported
"""
from setuptools import setup, Extension
from Cython.Build import cythonize
import numpy as np

extensions = [
    Extension(
        "sim_core",
        ["sim_core.pyx"],
        include_dirs=[np.get_include()],
        extra_compile_args=[
            "-O3",  # Maximum optimization
            "-march=native",  # Use CPU-specific instructions
            "-ffast-math",  # Fast floating point math
        ],
        extra_link_args=["-O3"],
    )
]

setup(
    name="sim_core",
    ext_modules=cythonize(
        extensions,
        compiler_directives={
            'language_level': "3",
            'boundscheck': False,
            'wraparound': False,
            'cdivision': True,
            'initializedcheck': False,
        },
        annotate=True,  # Generate .html file showing C interaction
    ),
    include_dirs=[np.get_include()],
)

print("""
✅ Compilation complete!

To use in your code:
    import sim_core
    
    # Use optimized functions
    results = sim_core.process_candle_batch_c(...)

Check sim_core.html for optimization opportunities (shows Python/C interaction)
""")

