// Exposes PyO3's interpreter cfgs (`Py_3_13`, `Py_GIL_DISABLED`, …) to this
// crate, for the few FFI calls whose name or presence depends on the version.
fn main() {
    pyo3_build_config::use_pyo3_cfgs();
}
