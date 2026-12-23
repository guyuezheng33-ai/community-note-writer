"""安全地按行改 .env 的单个键（不做整文件正则，避免再次把换行压平）。"""
import sys

KEY, VAL = sys.argv[1], sys.argv[2]
P = ".env"
lines = open(P, encoding="utf-8").read().replace("\r\n", "\n").split("\n")
out, done = [], False
for ln in lines:
    if ln.startswith(KEY + "="):
        out.append(f"{KEY}={VAL}")
        done = True
    else:
        out.append(ln)
if not done:
    out.append(f"{KEY}={VAL}")
open(P, "w", encoding="utf-8", newline="\n").write("\n".join(out).rstrip("\n") + "\n")
print(f"{KEY}={VAL} set={done} lines={len(out)}")
