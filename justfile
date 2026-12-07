project_root := justfile_directory()
python := project_root + "/.venv/bin/python"

test *args:
    {{python}} -m pytest -q {{project_root}}/tests {{args}}

vectors *args:
    {{python}} -m sp_interop.cli vectors {{args}}

interop *args:
    {{python}} -m sp_interop.cli interop {{args}}

projects *args:
    {{python}} -m sp_interop.cli projects {{args}}

ui *args:
    {{python}} -m sp_interop.cli ui {{args}}

install-app:
    {{python}} -m sp_interop.cli ui --install-app
