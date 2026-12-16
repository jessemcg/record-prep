"""Classification API reasoning settings shared by the GUI and headless tools."""
from ._model_schema import boolean

EFFORTS = ("provider-default", "none", "low", "medium", "high")
EFFORT_KEY = "classifier_reasoning_effort"


def configured_effort(config: dict) -> str:
    effort = config.get(EFFORT_KEY)
    if effort in EFFORTS:
        return effort
    if "classifier_disable_reasoning" in config:
        disabled = boolean(config["classifier_disable_reasoning"], number_values=True)
    else:
        disabled = not boolean(config.get("classifier_thinking_enabled"), True, number_values=True)
    return "none" if disabled else "provider-default"


def save_effort(config: dict, effort: str) -> None:
    if effort not in EFFORTS:
        raise ValueError("Invalid classification reasoning effort.")
    if effort != configured_effort(config):
        config[EFFORT_KEY] = effort
        config["classifier_disable_reasoning"] = effort == "none"


def reasoning_settings(effort: str) -> dict:
    # Keep historical model identities byte-compatible for both switch positions.
    if effort in ("none", "provider-default"):
        return {"disable_reasoning": effort == "none"}
    return {"disable_reasoning": False, "reasoning_effort": effort}


def effective_effort(settings: dict) -> str:
    return settings.get("reasoning_effort") or ("none" if settings.get("disable_reasoning") else "provider-default")


def request_controls(settings: dict) -> dict:
    effort = effective_effort(settings)
    if effort == "provider-default":
        return {}
    model = str(settings.get("model_id") or "").lower()
    if effort == "none" and "deepseek" not in model and ("kimi" in model or "moonshot" in model):
        return {"thinking": {"type": "disabled"}}
    return {"reasoning_effort": effort}
