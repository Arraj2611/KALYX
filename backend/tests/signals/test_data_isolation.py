from app.signals import __main__ as command


def test_no_package_data_path_points_at_the_real_folder_during_tests(real_paths):
    real_data_dir = real_paths["DATA_DIR"]
    paths = (command.DATA_DIR, command.STORE_PATH, command.KILL_FLAG_PATH, command.LOCK_PATH)

    assert not [path for path in paths if path == real_data_dir or real_data_dir in path.parents]


def test_a_bare_stop_during_tests_writes_nothing_real(real_paths, capsys):
    real_flag = real_paths["KILL_FLAG_PATH"]
    existed = real_flag.exists()

    def broken_setup():
        raise RuntimeError("settings cannot load")

    command.main(["stop"], deps_factory=broken_setup)

    assert command.KILL_FLAG_PATH.exists()
    assert real_flag.exists() == existed
