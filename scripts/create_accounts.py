"""Create a new private identity registry. Never overwrite an existing registry."""
import hashlib
import json
import os
import secrets

from core.runtime import identity_file


def main(tenants=("default",)):
    path = identity_file()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    codes = {}
    records = {}
    for tenant in tenants:
        for name, role in (("customer-1", "customer"), ("customer-2", "customer"),
                           ("agent-1", "agent"), ("agent-2", "agent"), ("admin", "admin"),
                           ("observer", "agent")):
            code = secrets.token_urlsafe(32)
            key = f"{tenant}/{name}"
            codes[key] = code
            records[key] = {"role": role, "name": name, "tenant": tenant,
                            "digest": hashlib.sha256(code.encode()).hexdigest()}
            if role == "customer":
                records[key]["account_id"] = secrets.token_hex(16)
            if name == "observer":
                records[key]["permissions"] = []
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise SystemExit("身份文件已存在。请使用另一 CREDITLIFE_IDENTITIES_FILE 路径，避免覆盖原账号。")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(records, handle, indent=2)
    print("以下个人访问码只显示一次，请分别保管，不要提交或分享。")
    for name, code in codes.items():
        print(name, code)


if __name__ == "__main__":
    main(("north", "south"))
