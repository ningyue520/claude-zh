"""Unified entry point for the packaged ClaudeZh.exe (GUI by default, CLI when flags are given)."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CLI_FLAGS = {'--status', '--patch', '--auto', '--restore', '--register-task', '--unregister-task',
             '--cleanup-legacy', '--install', '--setup-elevated',
             '--disable-updates', '--enable-updates', '--update-status'}
CLI_OPTS_WITH_VALUE = {'--target'}


def _is_cli(argv):
    for a in argv:
        if a in CLI_FLAGS or a in CLI_OPTS_WITH_VALUE or a.startswith('--target='):
            return True
    return False


if __name__ == '__main__':
    if _is_cli(sys.argv[1:]):
        import cli
        sys.exit(cli.main())
    import gui
    sys.exit(gui.main())
