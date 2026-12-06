"""SIGHUP hot-reload: re-read active.conf and update all config."""
import sys
import threading

import model_registry
import proxy_state
from proxy_logging import log


def reload_config(signum=None, frame=None, target_module=None):
    """SIGHUP handler: re-read active.conf and update proxy_state + target_module."""
    if target_module is None:
        target_module = sys.modules[__name__]

    with target_module._RELOAD_LOCK if hasattr(target_module, "_RELOAD_LOCK") else proxy_state._RELOAD_LOCK:
        env = proxy_state._parse_conf_env(getattr(target_module, "RELOAD_CONFIG_PATH", target_module.RELOAD_CONFIG_PATH))
        # Secrets: keychain first (cache cleared so rotations apply), legacy
        # conf only for names the keychain does not hold.
        proxy_state.clear_keychain_cache()
        secret_env = proxy_state.load_secret_env(
            getattr(target_module, "RELOAD_SECRET_PATH", proxy_state.RELOAD_SECRET_PATH))
        if secret_env:
            env.update({k: v for k, v in secret_env.items() if k not in env})
        if not env:
            log("[RELOAD] no config parsed from %s" % target_module.RELOAD_CONFIG_PATH, level="WARN")
            return

        if "LLAMA_BASE_URL" in env:
            base = env["LLAMA_BASE_URL"]
        else:
            host = env.get("LLAMA_HOST", "127.0.0.1")
            port = env.get("LLAMA_PORT", "8081")
            base = "http://%s:%s/v1" % (host, port)
        proxy_state.LLAMA_BASE = base
        setattr(target_module, "LLAMA_BASE", base)
        api_key = env.get("LLAMA_API_KEY", getattr(target_module, "LLAMA_API_KEY"))
        proxy_state.LLAMA_API_KEY = api_key
        setattr(target_module, "LLAMA_API_KEY", api_key)

        bt = env.get("BACKEND_TYPE", "")
        if not bt:
            low = base.lower()
            bt = "cloud" if ("deepseek" in low or "openai" in low or "api." in low) else "local"
        proxy_state.BACKEND_TYPE = bt
        setattr(target_module, "BACKEND_TYPE", bt)
        is_cloud = bt == "cloud"
        proxy_state.IS_CLOUD = is_cloud
        setattr(target_module, "IS_CLOUD", is_cloud)

        model = env.get("MODEL_NAME") or env.get("LLAMA_MODEL", getattr(target_module, "MODEL_NAME"))
        proxy_state.MODEL_NAME = model
        setattr(target_module, "MODEL_NAME", model)

        # DEF-306 补全: 并发数两处裸 int() 同样须 fail-safe(坏值炸 SIGHUP
        # 处理器 = 代理死亡), 解析失败保留旧值并 WARN。
        try:
            new_max = int(env.get("PROXY_MAX_CONCURRENT", "4" if is_cloud else "1"))
        except (TypeError, ValueError):
            new_max = getattr(target_module, "PROXY_MAX_CONCURRENT", 1)
            log("[RELOAD] WARN: PROXY_MAX_CONCURRENT='%s' 解析失败, 保留旧值 %s"
                % (env.get("PROXY_MAX_CONCURRENT"), new_max), level="WARN")
        old_max = getattr(target_module, "PROXY_MAX_CONCURRENT")
        if new_max != old_max:
            # 2026-12-05: 统一走 proxy_state.rebuild_llama_lock()——换新闸门
            # 对象 + 刷新所有消费副本（anthropic_proxy 等）。原先在此处手工
            # new 了**两个**不同的 Semaphore（proxy_state 一份、target_module
            # 一份），且 admin_server._adjust_concurrency 只改一份 → 动态
            # 并发调整对真实闸门不生效。现在单一入口，两处名字同步。
            proxy_state.rebuild_llama_lock(new_max, extra_targets=[target_module])
            log("[RELOAD] Semaphore rebuilt: %d -> %d" % (old_max, new_max))

        aliases = proxy_state.get_model_aliases()
        proxy_state.MODEL_ALIASES = aliases
        setattr(target_module, "MODEL_ALIASES", aliases)

        # Invalidate model aliases cache so get_model_aliases() rebuilds
        proxy_state.invalidate_model_aliases_cache()

        # Invalidate sensitive path regex cache so pattern changes take effect
        proxy_state.invalidate_sensitive_patterns_cache()

        # Rebuild cloud lock if route cloud concurrent changed
        # Rebuild cloud lock if route cloud concurrent changed
        try:
            new_cloud_cc = int(env.get("PROXY_ROUTE_CLOUD_CONCURRENT",
                               str(getattr(target_module, "PROXY_ROUTE_CLOUD_CONCURRENT", 2))))
        except (TypeError, ValueError):
            new_cloud_cc = getattr(target_module, "PROXY_ROUTE_CLOUD_CONCURRENT", 2)
            log("[RELOAD] WARN: PROXY_ROUTE_CLOUD_CONCURRENT='%s' 解析失败, 保留旧值 %s"
                % (env.get("PROXY_ROUTE_CLOUD_CONCURRENT"), new_cloud_cc), level="WARN")
        old_cloud_cc = getattr(target_module, "PROXY_ROUTE_CLOUD_CONCURRENT", 2)
        if new_cloud_cc != old_cloud_cc:
            proxy_state._cloud_lock = threading.Semaphore(new_cloud_cc)
            setattr(target_module, "_cloud_lock", threading.Semaphore(new_cloud_cc))
            log("[RELOAD] Cloud semaphore rebuilt: %d -> %d" % (old_cloud_cc, new_cloud_cc))

        for env_key, py_name, cast, cloud_def, local_def in target_module._RELOAD_SPEC if hasattr(target_module, "_RELOAD_SPEC") else proxy_state._RELOAD_SPEC:
            default = cloud_def if is_cloud else local_def
            raw = env.get(env_key, default)
            # DEF-306 修复: 值解析失败 → 拒绝该项保留旧值 + WARN(fail-safe),
            # 不让异常逃逸 SIGHUP 处理器(否则代理进程死亡)。
            try:
                val = proxy_state._cast_config_value(raw, cast)
            except (ValueError, TypeError) as _cfg_err:
                _old = getattr(proxy_state, py_name, None)
                log("[RELOAD] WARN: %s='%s' 解析失败(%s), 保留旧值 %r" % (
                    env_key, raw[:60], _cfg_err, _old), level="WARN")
                continue  # 跳过该项, 其余继续
            setattr(proxy_state, py_name, val)
            setattr(target_module, py_name, val)

        # Reload the model catalog (configs/models.json) and rebuild route
        # preferences. Runs AFTER the _RELOAD_SPEC loop so "$env" references
        # resolve against the freshly applied PROXY_CLOUD_MODEL. A rejected
        # (invalid) catalog keeps the previous one serving — logged, not fatal.
        model_registry.reload()
        prefs = model_registry.build_route_preferences()
        proxy_state.MODEL_ROUTE_PREFERENCES = prefs
        setattr(target_module, "MODEL_ROUTE_PREFERENCES", prefs)

        # Apply every catalog provider key_env found in the parsed conf env
        # (e.g. ZHIPU_API_KEY / KIMI_API_KEY from secret.local.conf) so provider
        # keys rotate on SIGHUP without per-provider _RELOAD_SPEC entries.
        for _pname in model_registry.list_providers():
            _ke = (model_registry.get_provider(_pname) or {}).get("key_env", "")
            if _ke and _ke != "LLAMA_API_KEY" and _ke in env:
                setattr(proxy_state, _ke, env[_ke])
                setattr(target_module, _ke, env[_ke])

        # Rebuild per-provider semaphores (catalog `concurrent` may have changed).
        proxy_state.rebuild_provider_locks()

        err = model_registry.last_error()
        if err:
            log("[RELOAD] %s" % err, level="WARN")
        else:
            log("[RELOAD] model catalog reloaded (source=%s, hash=%s)" % (
                "file" if model_registry.is_loaded_from_file() else "synthesized",
                model_registry.catalog_hash()))

        loop_thr = int(env.get("PROXY_LOOP_THRESHOLD", getattr(target_module, "PROXY_LOOP_THRESHOLD")))
        proxy_state.PROXY_LOOP_THRESHOLD = loop_thr
        setattr(target_module, "PROXY_LOOP_THRESHOLD", loop_thr)
        proxy_state.PROXY_LOOP_LEVEL2 = int(env.get("PROXY_LOOP_LEVEL2", str(loop_thr * 2)))
        setattr(target_module, "PROXY_LOOP_LEVEL2", int(env.get("PROXY_LOOP_LEVEL2", str(loop_thr * 2))))
        proxy_state.PROXY_LOOP_LEVEL3 = int(env.get("PROXY_LOOP_LEVEL3", str(loop_thr * 3)))
        setattr(target_module, "PROXY_LOOP_LEVEL3", int(env.get("PROXY_LOOP_LEVEL3", str(loop_thr * 3))))

        sat = (env.get("PROXY_CHARS_SATURATION") or env.get("PROXY_CTX_CHARS_LIMIT", "500000" if is_cloud else "180000"))
        proxy_state.PROXY_CHARS_SATURATION = int(sat)
        setattr(target_module, "PROXY_CHARS_SATURATION", int(sat))

        oom = (env.get("PROXY_OOM_SAFE_CHARS") or env.get("PROXY_PRE_TRUNCATE_CHARS", "10000000" if is_cloud else "200000"))
        proxy_state.PROXY_OOM_SAFE_CHARS = int(oom)
        setattr(target_module, "PROXY_OOM_SAFE_CHARS", int(oom))
        proxy_state.PROXY_PRE_TRUNCATE_CHARS = int(oom)
        setattr(target_module, "PROXY_PRE_TRUNCATE_CHARS", int(oom))

        # R13-R16: 后端可能随 reload 切换(local↔cloud),timings 能力探测的进程级
        # 状态须重置,避免跨后端切换后 timings_supported() 语义失真(评审 P2)。
        try:
            import diagnostics
            diagnostics.reset_timings_probe()
        except Exception:
            pass

        log("[RELOAD] OK: backend=%s base=%s model=%s concurrent=%d clear=%s ctx_limit=%s frozen=%d truncate=%s"
            % (bt, base[:60], model, new_max, getattr(target_module, "PROXY_CLEAR_ENABLED"),
               getattr(target_module, "PROXY_CTX_LIMIT_ENABLED"), getattr(target_module, "PROXY_FROZEN_HEAD"),
               getattr(target_module, "PROXY_CTX_TRUNCATE_STRATEGY")))
