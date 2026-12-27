import sys

from g4p_accounts import list_account_paths, make_account_path, ensure_accounts_dir
from g4p_battles import g4p_login


def _prompt(text: str, default: str | None = None) -> str:
    if default is None:
        return input(text).strip()
    value = input(f"{text} (default: {default}) ").strip()
    return value or default


def _list_accounts():
    paths = list_account_paths()
    if not paths:
        print("[INFO] No accounts found.")
        return []
    print("\n[INFO] Accounts:")
    for idx, p in enumerate(paths, 1):
        print(f"  [{idx}] {p}")
    return paths


def _add_account(login_type: str = "wx"):
    ensure_accounts_dir()
    label = "QQ" if login_type == "qq" else "微信"
    name = _prompt(f"账号文件名（{label}登录）", "qq" if login_type == "qq" else "account")
    path = make_account_path(name)
    if path.exists() and path.stat().st_size:
        print("[WARN] 账号文件已存在，请使用其他名称或通过登录检查刷新账号。")
        return 1
    print(f"[INFO] {label}扫码登录，账号文件: {path.name}")
    g4p_login(account_path=path, login_type=login_type)
    print(f"[OK] Account added: {path}")
    return 0


def _remove_account():
    paths = _list_accounts()
    if not paths:
        return
    raw = _prompt("Select account index to remove", "1")
    try:
        idx = int(raw)
    except ValueError:
        print("[ERROR] Invalid index.")
        return
    if not (1 <= idx <= len(paths)):
        print("[ERROR] Index out of range.")
        return
    path = paths[idx - 1]
    confirm = _prompt(f"Delete {path.name}? (y/N)", "n").lower()
    if confirm != "y":
        print("[INFO] Cancelled.")
        return
    path.unlink(missing_ok=True)
    print(f"[OK] Removed: {path}")


def main():
    if len(sys.argv) > 1 and sys.argv[1].lower() in ("qq", "wx"):
        return _add_account(sys.argv[1].lower())

    while True:
        print("\nG4P Account Manager:")
        print("  [1] 微信扫码登录")
        print("  [2] QQ 扫码登录")
        print("  [3] 账号列表")
        print("  [4] 删除账号")
        print("  [0] 退出")
        choice = _prompt("Your choice", "0")
        if choice == "1":
            _add_account("wx")
        elif choice == "2":
            _add_account("qq")
        elif choice == "3":
            _list_accounts()
        elif choice == "4":
            _remove_account()
        elif choice == "0":
            return 0
        else:
            print("[WARN] Invalid choice.")


if __name__ == "__main__":
    raise SystemExit(main())
