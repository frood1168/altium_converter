from altium_converter import kicad_env


def test_kicad_environ_drops_our_python(monkeypatch):
    monkeypatch.setenv("PYTHONHOME", r"C:\uv\python\cpython-3.12")
    monkeypatch.setenv("PYTHONPATH", r"C:\somewhere")
    monkeypatch.setenv("VIRTUAL_ENV", r"C:\repo\.venv")
    monkeypatch.setenv("__PYVENV_LAUNCHER__", r"C:\repo\.venv\Scripts\python.exe")
    monkeypatch.setenv("KICAD_TEST_KEEP", "1")
    env = kicad_env.kicad_environ()
    assert not {"PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"} & set(env)
    assert env["KICAD_TEST_KEEP"] == "1"
