# Rearrage-files-on-disk-in-accordance-with-layout-of-another-disk
Rearrage files in path1 in accordance with layout in path2  moving non-matched files into path3

Both latest versions seem to work correctly as they produce same summary counts on test files structure created by Gemini written script (setup_test_tree.py) and have passed automatic validation (verify_test_tree.py). Minor bugs might still remain.

Notes:

With Gemini Hydrogen it seems it makes sense to instruct it to validate patches for `git apply` in its Python environment - made "corrupt patch" errors much less often.

Overall IIRC scripts took many turns (~20-30 total for both) to dedug to pass all automatic validation tests.
