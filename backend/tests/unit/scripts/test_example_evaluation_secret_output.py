"""The Azure evaluation example must not print API-key material (GOO-591)."""

import os
import subprocess
import sys
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[3] / "examples" / "evaluate_with_azure_openai.py"
)

_CONFIDENT_KEY = "confidentkeyAAAABBBBCCCCDDDDEEEEFFFFGGGG"
_AZURE_KEY = "azurekey0123456789abcdef0123456789abcdef"


def test_configuration_check_reports_presence_without_key_material() -> None:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("AZURE_OPENAI_", "CONFIDENT_"))
    }
    env["CONFIDENT_API_KEY"] = _CONFIDENT_KEY
    env["AZURE_OPENAI_CHAT_API_KEY"] = _AZURE_KEY
    env["PYTHONIOENCODING"] = "utf-8"
    # No endpoint or deployment: the script stops after its configuration
    # check, before it imports deepeval or calls any service.
    result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )

    assert result.returncode == 1
    assert "Azure OpenAI configuration incomplete" in result.stdout
    assert "Azure API Key: set" in result.stdout
    assert "Confident AI Key: set" in result.stdout
    for secret in (_CONFIDENT_KEY, _AZURE_KEY):
        assert secret[:8] not in result.stdout
        assert secret[:8] not in result.stderr
