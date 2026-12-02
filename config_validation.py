"""Validate and normalize saved review configurations."""

from review_core import TARGET_WIDTHS, parse_figma_url, validate_rect, validate_target_url


def validate_config(payload, project_exists, upload_lookup):
    if not isinstance(payload, dict):
        raise ValueError("Некорректная конфигурация")
    has_shared_source = bool(payload.get("figmaUrl"))
    file_key, container_id = parse_figma_url(payload["figmaUrl"]) if has_shared_source else (None, None)
    target_url = validate_target_url(payload["targetUrl"]) if payload.get("targetUrl") else None
    project_id = payload.get("projectId") or "default"
    if not isinstance(project_id, str):
        raise ValueError("Некорректный проект")
    if not project_exists(project_id):
        raise ValueError("Проект не найден")
    variants = payload.get("variants")
    if not isinstance(variants, dict):
        raise ValueError("Сначала найдите варианты Figma")
    selected = 0
    clean = {}
    for width in TARGET_WIDTHS:
        key = str(width)
        item = variants.get(key) or {}
        if not isinstance(item, dict):
            raise ValueError("Некорректный вариант для %s" % key)
        node_id = item.get("nodeId")
        if node_id:
            if not isinstance(node_id, str) or not all(part.isdigit() for part in node_id.split(":")):
                raise ValueError("Некорректный ID фрейма для %s" % key)
            viewport = item.get("viewportWidth", width)
            if type(viewport) is not int or viewport < 200 or viewport > 4000:
                raise ValueError("Некорректная ширина viewport для %s" % key)
            crop = item.get("crop")
            if crop is not None:
                # Full dimensions are checked after downloading the PNG.
                validate_rect(crop, 100000, 100000)
            exclusions = item.get("exclusions") or []
            if not isinstance(exclusions, list) or len(exclusions) > 30:
                raise ValueError("Некорректные исключения")
            for exclusion in exclusions:
                validate_rect(exclusion, 100000, 100000, "Исключение")
            bindings = item.get("bindings") or []
            if not isinstance(bindings, list) or len(bindings) > 30:
                raise ValueError("Некорректные привязки элементов")
            clean_bindings = []
            for binding in bindings:
                node = binding.get("nodeId") if isinstance(binding, dict) else None
                selector = binding.get("selector") if isinstance(binding, dict) else None
                if (not isinstance(node, str) or not all(part.isdigit() for part in node.split(":")) or
                        not isinstance(selector, str) or not selector.strip() or len(selector) > 300):
                    raise ValueError("Для привязки нужны ID узла Figma и CSS-селектор")
                if any(existing["nodeId"] == node or existing["selector"] == selector.strip()
                       for existing in clean_bindings):
                    raise ValueError("ID узла Figma и CSS-селектор должны использоваться только в одной привязке")
                clean_bindings.append({"nodeId": node, "selector": selector.strip()})
            source_url = item.get("figmaUrl") or payload.get("figmaUrl")
            source_key, source_node = parse_figma_url(source_url or "")
            implementation_url = item.get("targetUrl") or target_url
            upload_id = item.get("screenshotId")
            if upload_id:
                upload = upload_lookup(upload_id)
                if not upload or upload["project_id"] != project_id:
                    raise ValueError("Снимок для %s не найден в проекте" % key)
            elif not implementation_url:
                raise ValueError("Укажите URL реализации или загрузите снимок для %s" % key)
            if implementation_url:
                implementation_url = validate_target_url(implementation_url)
            variant_scenario = validate_scenario(item.get("scenario", payload.get("scenario")))
            clean[key] = {"nodeId": node_id, "viewportWidth": viewport,
                          "figmaUrl": source_url, "fileKey": source_key, "containerNodeId": source_node,
                          "targetUrl": implementation_url, "screenshotId": upload_id,
                          "scenario": variant_scenario, "crop": crop,
                          "exclusions": exclusions, "bindings": clean_bindings}
            selected += 1
        else:
            clean[key] = None
    if not selected:
        raise ValueError("Выберите хотя бы один фрейм")
    return {"projectId": project_id,
            "figmaUrl": payload.get("figmaUrl"), "fileKey": file_key,
            "containerNodeId": container_id, "targetUrl": target_url,
            "theme": payload.get("theme") if payload.get("theme") in ("light", "dark") else "light",
            "locale": str(payload.get("locale") or "ru-RU")[:30],
            "buildId": str(payload.get("buildId") or "")[:100],
            "scenario": validate_scenario(payload.get("scenario")),
            "variants": clean}


def validate_scenario(scenario):
    scenario = scenario or []
    if not isinstance(scenario, list) or len(scenario) > 20:
        raise ValueError("Сценарий должен содержать не более 20 шагов")
    clean_scenario = []
    for step in scenario:
        if not isinstance(step, dict) or step.get("action") not in ("waitFor", "click", "fill", "focus"):
            raise ValueError("Некорректный шаг сценария")
        selector = step.get("selector")
        if not isinstance(selector, str) or not selector.strip() or len(selector) > 300:
            raise ValueError("Укажите CSS-селектор шага сценария")
        action = step["action"]
        clean_step = {"action": action, "selector": selector.strip()}
        if action == "fill":
            value = step.get("value")
            if not isinstance(value, str) or len(value) > 500:
                raise ValueError("Тестовое значение должно быть строкой до 500 символов")
            if any(word in selector.lower() for word in ("password", "passwd", "secret", "token")):
                raise ValueError("Пароли и секреты нельзя сохранять в сценарии")
            clean_step["value"] = value
        clean_scenario.append(clean_step)
    return clean_scenario


