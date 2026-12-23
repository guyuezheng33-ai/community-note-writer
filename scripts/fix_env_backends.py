"""安全改 .env 单行：读备份、按行替换 SEARCH_BACKENDS，再写回（带换行，无 BOM）。"""
import re
import shutil

BACKUP = r"data\ops\_design\env_backup_20261223_1805.txt"
TARGET = ".env"

shutil.copyfile(BACKUP, TARGET)
text = open(TARGET, encoding="utf-8", newline="").read()
# 备份本身可能已被压平（同一行），先按 "KEY=" 边界切开重建行
raw = text.replace("\r\n", "\n")
if raw.count("\n") <= 2:
    raw = re.sub(r"([A-Z0-9_]+=)", r"\n\1", raw)
    raw = raw.replace("## Local credentials", "\n# Local credentials")
lines = [ln for ln in raw.split("\n")]
out = []
done = False
for ln in lines:
    if ln.startswith("SEARCH_BACKENDS="):
        out.append("SEARCH_BACKENDS=cache,wikifacts")
        done = True
    else:
        out.append(ln)
if not done:
    out.append("SEARCH_BACKENDS=cache,wikifacts")
open(TARGET, "w", encoding="utf-8", newline="\n").write("\n".join(out) + "\n")
print("lines", len(out), "SEARCH_BACKENDS ok:", done)
