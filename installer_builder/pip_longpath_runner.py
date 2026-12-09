import builtins
import io
import os
import shutil
import sys


def _lp(p):
    if isinstance(p, str) and p and not p.startswith("\\\\?\\"):
        ap = os.path.abspath(p)
        if len(ap) >= 210:
            if ap.startswith("\\\\"):
                return "\\\\?\\UNC\\" + ap[2:]
            return "\\\\?\\" + ap
    return p


_orig_open = builtins.open
_orig_makedirs = os.makedirs
_orig_mkdir = os.mkdir
_orig_chmod = os.chmod
_orig_unlink = os.unlink
_orig_rmdir = os.rmdir
_orig_stat = os.stat
_orig_lstat = os.lstat
_orig_listdir = os.listdir
_orig_scandir = os.scandir
_orig_rename = os.rename
_orig_replace = os.replace


def _safe_open(file, *args, **kwargs):
    return _orig_open(_lp(file), *args, **kwargs)


def _safe_makedirs(name, mode=0o777, exist_ok=False):
    return _orig_makedirs(_lp(name), mode=mode, exist_ok=exist_ok)


def _safe_mkdir(path, *args, **kwargs):
    return _orig_mkdir(_lp(path), *args, **kwargs)


def _safe_chmod(path, *args, **kwargs):
    return _orig_chmod(_lp(path), *args, **kwargs)


def _safe_unlink(path, *args, **kwargs):
    return _orig_unlink(_lp(path), *args, **kwargs)


def _safe_rmdir(path, *args, **kwargs):
    return _orig_rmdir(_lp(path), *args, **kwargs)


def _safe_stat(path, *args, **kwargs):
    return _orig_stat(_lp(path), *args, **kwargs)


def _safe_lstat(path, *args, **kwargs):
    return _orig_lstat(_lp(path), *args, **kwargs)


def _safe_listdir(path="."):
    return _orig_listdir(_lp(path))


def _safe_scandir(path="."):
    return _orig_scandir(_lp(path))


def _safe_rename(src, dst, *args, **kwargs):
    return _orig_rename(_lp(src), _lp(dst), *args, **kwargs)


def _safe_replace(src, dst, *args, **kwargs):
    return _orig_replace(_lp(src), _lp(dst), *args, **kwargs)


builtins.open = _safe_open
io.open = _safe_open
os.makedirs = _safe_makedirs
os.mkdir = _safe_mkdir
os.chmod = _safe_chmod
os.unlink = _safe_unlink
os.remove = _safe_unlink
os.rmdir = _safe_rmdir
os.stat = _safe_stat
os.lstat = _safe_lstat
os.listdir = _safe_listdir
os.scandir = _safe_scandir
os.rename = _safe_rename
os.replace = _safe_replace


def _cleanup_deep_license_and_dev_files():
    site_pkg = os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "Lib", "site-packages")
    if not os.path.isdir(_lp(site_pkg)):
        return
    for entry in os.listdir(site_pkg):
        if entry.lower().endswith(".dist-info"):
            lic_dir = os.path.join(site_pkg, entry, "licenses")
            if os.path.isdir(_lp(lic_dir)):
                shutil.rmtree(_lp(lic_dir), ignore_errors=True)
    for rel in (
        ("torch", "include"),
        ("torch", "test"),
        ("PySide6", "include"),
        ("PySide6", "glue"),
        ("PySide6", "translations"),
    ):
        d = os.path.join(site_pkg, *rel)
        if os.path.isdir(_lp(d)):
            shutil.rmtree(_lp(d), ignore_errors=True)
    torch_lib = os.path.join(site_pkg, "torch", "lib")
    if os.path.isdir(_lp(torch_lib)):
        for fn in os.listdir(torch_lib):
            if fn.lower().endswith((".lib", ".pdb")):
                try:
                    os.unlink(os.path.join(torch_lib, fn))
                except OSError:
                    pass


def main():
    from pip._internal.cli.main import main as pip_main
    rc = pip_main(sys.argv[1:])
    try:
        _cleanup_deep_license_and_dev_files()
    except Exception:
        pass
    sys.exit(rc)


if __name__ == "__main__":
    main()
