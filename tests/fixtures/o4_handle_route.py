# Frozen copy of Handler._handle_route at commit b74b30b (the pre-extraction original), used by
# tests/test_bags.py::test_route_core_extraction_is_byte_identical so the test does not need git history (HELM public release).
class Handler:
    def _handle_route(self, body: dict, started: float):
        # ---- HELM-25 input validation (20260817) — runs FIRST, on the raw
        # caller body, before any server-side mutation (priority resolution,
        # semantic-model rewrite). SOFT-REJECT rollout: violations are logged
        # with a distinct event and the request is STILL SERVED; the 400 path
        # only fires when route_validation.hard_reject is flipped on in
        # helm-routes.yaml (default OFF, operator-gated).
        if _rv_enabled():
            _rv_violations = _validate_route_body(body)
            if _rv_violations:
                _hard = _rv_hard_reject()
                log_line({
                    "event": ("route_validation_hard_reject" if _hard
                              else "route_validation_soft_violation"),
                    "task_id": (body.get("task_id") if isinstance(body, dict) else None),
                    "agent_id": (body.get("agent_id") if isinstance(body, dict) else None),
                    "app_id": (body.get("app_id") if isinstance(body, dict) else None),
                    "violation_count": len(_rv_violations),
                    "violations": _rv_violations[:10],
                    "mode": "hard_reject" if _hard else "log_only",
                })
                if _hard:
                    return self._reply(400, {
                        "error": "route_validation_failed",
                        "violations": _rv_violations[:10],
                        "contract": "lib.helm_client 1.0.0-helm29",
                    })
        task_id = body.get("task_id") or f"t-{int(started*1000)}"
        # HELM-14 semantic model names: helm/* in `model` resolves to a
        # classification and overrides task_type (logged). Literal model
        # names in `model` remain ignored by /route exactly as before.
        _sem_err = _apply_semantic_model_chat(body)
        if _sem_err:
            return self._reply(400, _sem_err)
        _live_route_apply(body)  # HELM-201: opt-in live_route:"auto" detector (no-op otherwise)
        task_type = body.get("task_type") or "drafting"
        agent_id = body.get("agent_id", "unknown")
        # Cloud-cascade (spec 2026-07-18 §3/§5, rev 20260718-2): honor-system app_id
        # on loopback. llm_access = ORDERED preference list; absent/unknown ->
        # helm-apps.yaml `default` block => ["FORGE"] (local-only).
        app_id = body.get("app_id")
        app_llm_access = resolve_app_llm_access(app_id)
        # Stage-1: per-run governance — effective = paid-gated attenuation of the
        # app's permanent list (a run may reorder/remove, NEVER add). Stashed on
        # the body (== the dispatch payload) for the escape-relax gate only when
        # it names a cloud modality; knob-less requests are untouched.
        effective_llm_access, _gov_log = _stage1_effective_access(
            body, agent_id, app_id, app_llm_access)
        _stage1_stash_effective(body, effective_llm_access)
        body["priority"] = _resolve_priority(agent_id, body.get("priority"))  # component D
        body["never_cloud"] = _resolve_never_cloud(agent_id, body.get("never_cloud"))  # v2 cloud-decouple
        # WS2 20260801: logging-only identity enrichment. Computed AFTER priority
        # resolution so _ident["priority"] is the resolved value already logged.
        # /route never honored `user` for routing; the explicit "agent_id" below
        # therefore always wins and id_source=="user" flags a misidentified caller.
        _ident = identify(body, "unknown")
        _identity_record(_ident, self)   # HELM-241
        lane = body.get("lane", "default")
        classification = classify(task_type, agent_id)
        blocked, reason = _gpu_blocked()

        # Lane enforcement
        if lane == "private_local" and blocked:
            latency = int((time.time() - started) * 1000)
            log_line({
                **_ident,  # WS2: agent_id/id_source/app_id/priority
                "event": "queue_private_unavail", "task_id": task_id,
                "agent_id": agent_id, "classification": classification,
                "lane": lane, "reason": reason, "latency_ms": latency,
            })
            return self._reply(503, {
                "status": "QUEUED", "reason": f"private_local unavailable: {reason}",
                "task_id": task_id,
            })

        # Compute the pre-override chain so audit can record original_tier
        # when forced-model gate fired.
        original_chain = pick_tier_chain(
            classification, agent_id, blocked, _suppress_forced=True,
            llm_access=effective_llm_access,
        )
        original_tier = original_chain[0][0] if original_chain else None

        chain = pick_tier_chain(classification, agent_id, blocked,
                                llm_access=effective_llm_access)
        # Stage-1 #3a: per-token price cap (no cap => chain unchanged).
        _pre_price_chain = chain
        chain = filter_tiers_by_price(chain, body.get("max_price_per_mtok"), _prices)
        if _pre_price_chain and not chain:
            log_line({**_ident,
                      "event": "price_cap_no_tiers", "task_id": task_id,
                      "agent_id": agent_id, "app_id": app_id,
                      "max_price_per_mtok": body.get("max_price_per_mtok")})
            return self._reply(503, {"error": "price_cap_no_eligible_tiers",
                                     "max_price_per_mtok": body.get("max_price_per_mtok"),
                                     "task_id": task_id})
        chain, _cloud_refusal = _prepend_cloud_lane(chain, body, agent_id)  # HELM-201
        if _cloud_refusal:
            return self._reply(403, {**_cloud_refusal, "task_id": task_id})
        chain, lane_note = _apply_lane(chain, lane)
        if not chain and lane_note == "cost_sensitive:lane_blocked":
            # HELM-101: cost_sensitive with no local tier in the chain -> 503,
            # never silent cloud escape.
            log_line({**_ident, "event": "lane_blocked", "task_id": task_id,
                      "agent_id": agent_id, "app_id": app_id, "lane": lane,
                      "classification": classification})
            return self._reply(503, {
                "error": "lane_blocked", "lane": lane,
                "classification": classification,
                "agent_id": agent_id, "task_id": task_id,
            })
        if not chain:
            # Forced + fail_closed with no usable forced chain → surface 503
            return self._reply(503, {
                "error": "forced_model_unavailable_fail_closed",
                "classification": classification,
                "agent_id": agent_id,
            })

        # _apply_priority is ORDER ONLY. Priority gates cloud at dispatch() via
        # _cloud_gate (HELM-148); it cannot empty the chain here.
        priority = body.get("priority")
        chain, prio_note = _apply_priority(chain, priority)

        status, resp, tier_key, tier_spec, attempts = _dispatch_with_fallback(
            chain, body, task_id=task_id, agent_id=agent_id,
        )
        latency = int((time.time() - started) * 1000)
        usage = _extract_usage(resp if isinstance(resp, dict) else {},
                               tier_spec.get("provider"),
                               body if isinstance(body, dict) else {})
        forced_active = (tier_key == "FORCED")
        log_line({
            **_ident,  # WS2: agent_id/id_source/app_id/priority (explicit keys below win)
            "event": "route", "task_id": task_id, "agent_id": agent_id,
            "app_id": app_id, "llm_access": app_llm_access,  # cloud-cascade §5 audit
            "model_semantic": body.get("_semantic_model"),  # HELM-14
            "classification": classification, "lane": lane,
            "priority": priority, "priority_enforced": prio_note,
            "gpu_blocked": blocked, "gpu_reason": reason,
            "tier": tier_key, "provider": tier_spec.get("provider"),
            "model": tier_spec.get("model"), "status": status,
            "latency_ms": latency, "attempts": attempts,
            "tokens_prompt": usage["prompt"],
            "tokens_completion": usage["completion"],
            "tokens_estimated": usage["estimated"],
            # HELM-250: which estimator WOULD run / did run (tiktoken | chars4); provider
            # counts are the source whenever tokens_estimated is False.
            "tokens_estimator": _token_estimator_name() if usage["estimated"] else "provider",
            **_ollama_reply_fields(resp),  # HELM-250: done_reason + thinking_chars (Ollama replies only)
            "forced_model": forced_active,
            "original_tier": original_tier if forced_active else None,
            "spark_only_mode": _spark_only_enabled(),
            "provider_class": _provider_class(tier_spec.get("provider"), tier_spec.get("model")),
            **_wr_wait_fields(body),
            **_gate_wait_fields(body),  # HELM-253: gate_wait_ms + gate_scope
            **_lounge_fields(body),  # R2 O-3 (§3.10): lounge, deadline, hold, boarding fields
            **_options_applied_fields(body),  # HELM-240: caller sampling knobs applied (absent if none)
            **_ollama_timeout_fields(body),  # HELM-248: tier-resolved Ollama timeout the call ran under
            **_gov_log,  # Stage-1 audit: effective route + blocks (only when knobs present)
        })
        _record_metric({
            "classification": classification, "lane": lane, "gpu_blocked": blocked,
            "tier": tier_key, "status": status, "latency_ms": latency,
            "tokens_prompt": usage["prompt"], "tokens_completion": usage["completion"],
            "forced_model": forced_active, "lane_enforced": lane_note,
            "provider_class": _provider_class(tier_spec.get("provider"), tier_spec.get("model")),
            "task_id": task_id, "agent_id": agent_id, "model": tier_spec.get("model"),
            "model_semantic": body.get("_semantic_model"),  # HELM-14: visible in /rationale recent_decisions
            "ts": datetime.now(timezone.utc).isoformat(),
        })
        _route_headers = {
            "X-Helm-Tier": tier_key or "",
            "X-Helm-Model": tier_spec.get("model") or "",
            "X-Helm-Provider": tier_spec.get("provider") or "",
            "X-Helm-Task-Id": task_id,
            "X-Helm-Attempts": str(attempts),
        }
        _route_headers.update(_pressure_headers())  # HELM-64 P1
        _maybe_log_pressure()                        # HELM-64 P1 (throttled)
        self._reply_with_meta(status, resp, _route_headers)
