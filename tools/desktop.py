"""Entry point shared by the desktop window, CLI and worker executable."""
import sys


def boot():
    if sys.platform == "win32" and len(sys.argv) == 1:
        import ctypes
        ctypes.windll.kernel32.FreeConsole()
    from conductor_fleet.cli import main
    return main()


if __name__ == "__main__":
    raise SystemExit(boot())
