# -*- coding: utf-8 -*-
"""可换供应商的模型客户端 —— 只用标准库。

**这个项目原本一行模型 API 都不调。** 摘要一直是由编码 agent（Claude Code /
Codex / Cursor …）读 `data/shortlist.json`、按 AGENTS.md 的规矩写、再写回库里的。
那条路质量更高，因为 agent 能真的去把原文读一遍再引用。

这个模块是**第二条路**，给两种情况用：
  1. 无人值守：没有 agent 在场，也要把当天的简报填完
  2. 换模型：想用 DeepSeek / Qwen / 本地 Ollama 跑，而不是绑死在某一家

两种请求形状都支持，靠 `api_style` 选：
  `openai`    POST {base_url}/chat/completions —— OpenAI / DeepSeek / Moonshot /
              Qwen(DashScope 兼容模式) / 智谱 / Ollama / LM Studio / vLLM，
              以及 Anthropic 自己的 OpenAI 兼容端点，都是这个形状
  `anthropic` POST {base_url}/v1/messages —— Anthropic 原生

配置在 `config/settings.json` 的 `llm` 段，密钥只从**环境变量**读，
永远不落到配置文件或日志里：

    "llm": {
      "enabled": false,
      "api_style": "openai",
      "base_url": "https://api.deepseek.com/v1",
      "model": "deepseek-chat",
      "api_key_env": "DEEPSEEK_API_KEY",
      "temperature": 0.2,
      "max_tokens": 4096,
      "timeout_sec": 120
    }

命令：
    python scripts/llm.py --check            看当前配好的是哪家，并发一次最小请求
    python scripts/llm.py --ask "一句话自我介绍"
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

import _bootstrap  # noqa: F401

from config import settings


class LLMError(RuntimeError):
    pass


def config() -> dict:
    cfg = dict(settings().get("llm") or {})
    # 环境变量优先于配置文件：换一家试跑时不用改文件，也不会误提交
    for k, env in (("api_style", "PMRADAR_LLM_STYLE"),
                   ("base_url", "PMRADAR_LLM_BASE_URL"),
                   ("model", "PMRADAR_LLM_MODEL"),
                   ("api_key_env", "PMRADAR_LLM_KEY_ENV")):
        if os.environ.get(env):
            cfg[k] = os.environ[env]
    return cfg


def api_key(cfg: dict | None = None) -> str:
    cfg = cfg or config()
    # 只认环境变量名，不认值。配置文件里存密钥迟早会被提交上去。
    name = cfg.get("api_key_env") or "PMRADAR_LLM_API_KEY"
    return os.environ.get(name, "")


def available() -> tuple[bool, str]:
    cfg = config()
    if not cfg.get("enabled"):
        return False, "未启用（config/settings.json 的 llm.enabled=false）"
    if not cfg.get("base_url") or not cfg.get("model"):
        return False, "缺 base_url 或 model"
    if not api_key(cfg) and "localhost" not in cfg["base_url"] \
            and "127.0.0.1" not in cfg["base_url"]:
        return False, f"环境变量 {cfg.get('api_key_env')} 没设"
    return True, f"{cfg['model']} @ {cfg['base_url']}（{cfg.get('api_style')}）"


def _post(url: str, payload: dict, headers: dict, timeout: int) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json",
                                          **headers})
    # 本地模型走 127.0.0.1 时必须绕开系统代理，否则会被代理拒掉
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({})
                                         if "127.0.0.1" in url or "localhost" in url
                                         else urllib.request.ProxyHandler())
    try:
        with opener.open(req, timeout=timeout) as f:
            return json.loads(f.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "ignore")[:400]
        raise LLMError(f"HTTP {e.code}: {body}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise LLMError(f"{e.__class__.__name__}: {e}") from None


def complete(prompt: str, *, system: str = "", retries: int = 2) -> str:
    """一次问答。返回纯文本；失败抛 LLMError，绝不返回空字符串冒充成功。"""
    ok, why = available()
    if not ok:
        raise LLMError(why)
    cfg = config()
    style = (cfg.get("api_style") or "openai").lower()
    base = cfg["base_url"].rstrip("/")
    key = api_key(cfg)
    timeout = int(cfg.get("timeout_sec", 120))

    if style == "anthropic":
        url = f"{base}/v1/messages" if not base.endswith("/v1") else f"{base}/messages"
        payload = {"model": cfg["model"],
                   "max_tokens": int(cfg.get("max_tokens", 4096)),
                   "temperature": float(cfg.get("temperature", 0.2)),
                   "messages": [{"role": "user", "content": prompt}]}
        if system:
            payload["system"] = system
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
    else:
        url = f"{base}/chat/completions"
        msgs = ([{"role": "system", "content": system}] if system else []) + \
               [{"role": "user", "content": prompt}]
        payload = {"model": cfg["model"], "messages": msgs,
                   "temperature": float(cfg.get("temperature", 0.2)),
                   "max_tokens": int(cfg.get("max_tokens", 4096))}
        headers = {"Authorization": f"Bearer {key}"} if key else {}

    last = None
    for attempt in range(retries + 1):
        try:
            r = _post(url, payload, headers, timeout)
        except LLMError as e:
            last = e
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            raise
        if style == "anthropic":
            parts = r.get("content") or []
            return "".join(p.get("text", "") for p in parts
                           if p.get("type") == "text").strip()
        ch = (r.get("choices") or [{}])[0]
        return ((ch.get("message") or {}).get("content") or "").strip()
    raise last or LLMError("unreachable")


def main() -> int:
    ap = argparse.ArgumentParser(description="可换供应商的模型客户端")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--ask")
    a = ap.parse_args()
    ok, why = available()
    print(("✅ " if ok else "❌ ") + why)
    if not ok:
        print("\n配置在 config/settings.json 的 llm 段；密钥只从环境变量读。")
        print("例：set DEEPSEEK_API_KEY=... 然后把 llm.enabled 改成 true")
        return 1
    if a.ask or a.check:
        try:
            out = complete(a.ask or "用一句话说明你是哪个模型。")
        except LLMError as e:
            print(f"❌ 调用失败: {e}")
            return 1
        print("—" * 60)
        print(out[:2000])
    return 0


if __name__ == "__main__":
    sys.exit(main())
