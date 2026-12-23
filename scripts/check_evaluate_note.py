"""验证评分链路（evaluate_note）：把刚写出的法文 note 交给官方评分接口，看是否被接受。

不提交、不消耗写额度；只验证"note 文本 + 来源"在官方接口上能走通。
"""
import sys
sys.path.insert(0, "src")
from dotenv import load_dotenv
load_dotenv()
from cnapi import oauth2

NOTE = ("La défense des consultations médicales non remboursées par David Lisnard n'est pas "
        "confirmée ; selon Franceinfo en 2026, concernant le panier de soins obligatoires, il "
        "souhaite qu'il soit déterminé par le Parlement. "
        "https://www.franceinfo.fr/politique/david-lisnard/en-quoi-consiste-le-projet-de-privatisation-partielle-de-la-securite-sociale-que-propose-david-lisnard-denonce-par-les-autres-candidats-a-la-presidentielle_8329173.html")

# 任取当前 feed 里的一个真实 post_id（只用于接口校验，不写提交）
from cnapi.get_api_eligible_posts import get_posts_eligible_for_notes  # noqa: E402
posts = get_posts_eligible_for_notes(test_mode=True) or []
if isinstance(posts, dict):
    posts = posts.get("posts") or []
pid = None
for p in posts:
    pid = getattr(getattr(p, "post", p), "post_id", None) or pid
print("post_id used:", pid)
try:
    out = oauth2.evaluate_note(NOTE, pid)
    print("evaluate ok:", str(out)[:300])
except Exception as exc:  # noqa: BLE001
    print("evaluate ERR:", type(exc).__name__, str(exc)[:200])
