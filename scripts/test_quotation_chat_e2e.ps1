#requires -Version 5.1
[CmdletBinding()]
param(
    [string]$AgentRepo = '',
    [ValidateSet('quick', 'full')]
    [string]$Mode = 'full',
    [string]$PytestArgs = ''
)

$ErrorActionPreference = 'Stop'
$gatewayRepo = Split-Path -Parent $PSScriptRoot
if (-not $AgentRepo) {
    $AgentRepo = Join-Path (Split-Path -Parent $gatewayRepo) 'Module AI - Agent'
}

if (-not (Test-Path -LiteralPath $gatewayRepo -PathType Container)) {
    Write-Error "Missing Auth_gateway repo: $gatewayRepo"
    exit 1
}
if (-not (Test-Path -LiteralPath $AgentRepo -PathType Container)) {
    Write-Error "Missing Module AI - Agent repo: $AgentRepo (pass -AgentRepo <path>)"
    exit 1
}

$gwPython = Join-Path $gatewayRepo '.venv/Scripts/python.exe'
$agentPython = Join-Path $AgentRepo '.venv/Scripts/python.exe'

if (-not (Test-Path -LiteralPath $gwPython -PathType Leaf)) {
    Write-Error "Missing Auth_gateway venv interpreter: $gwPython"
    exit 1
}
if (-not (Test-Path -LiteralPath $agentPython -PathType Leaf)) {
    Write-Error "Missing Module AI - Agent venv interpreter: $agentPython"
    exit 1
}

$runner = @'
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

gw_repo = Path(sys.argv[1]).resolve()
agent_repo = Path(sys.argv[2]).resolve()
gw_python = Path(sys.argv[3]).resolve()
agent_python = Path(sys.argv[4]).resolve()
mode = sys.argv[5]
extra_args = sys.argv[6:]

required_gw = [
    "tests/unit/test_quotation_reconciliation.py",
    "tests/unit/test_quotation_preview_and_pagination.py",
    "tests/unit/test_quote_execution_recovery.py",
    "tests/unit/test_quotation_pdf_review.py",
    "tests/unit/test_partner_parent_lookup.py",
    "tests/unit/test_quote_approval_delivery.py",
    "tests/unit/test_quote_approval_sync.py",
    "tests/integration/test_quotation_chat_approval_e2e.py",
]
required_agent = [
    "tests/integration/test_quote_43_scenarios.py",
    "tests/integration/test_quote_multiline_telegram.py",
    "tests/integration/test_quote_v1_beta_acceptance.py",
    "tests/integration/test_quote_multiline_contact_and_product.py",
    "tests/integration/test_turn_effect_policy.py",
    "tests/unit/test_quote_five_bugs_regression.py",
]

for rel in required_gw:
    if not (gw_repo / rel).is_file():
        print(f"ERROR: Missing required Gateway test file: {rel}", file=sys.stderr)
        sys.exit(2)
for rel in required_agent:
    if not (agent_repo / rel).is_file():
        print(f"ERROR: Missing required Agent test file: {rel}", file=sys.stderr)
        sys.exit(2)

ignore_files = shutil.ignore_patterns(
    ".env", ".env.*", "*.env", "*.pem", "*.key", "__pycache__", "*.pyc",
    ".agent_data", "data", "*.db", "*.db-*", "*.sqlite*", "*.log", ".venv", ".git",
)

def run_suite(label, cmd, cwd, env):
    print(f"\n=== [{label}] ===", flush=True)
    res = subprocess.run(cmd, cwd=cwd, env=env, check=False)
    if res.returncode == 5:
        print(f"ERROR: [{label}] collected 0 tests!", file=sys.stderr)
    return res.returncode

with TemporaryDirectory(prefix="quotation-e2e-runner-") as sandbox:
    root = Path(sandbox)
    gw_copy = root / "gateway"
    gw_copy.mkdir()
    for d in ("alembic", "app", "scripts", "tests"):
        shutil.copytree(gw_repo / d, gw_copy / d, ignore=ignore_files)
    for f in ("alembic.ini", "pyproject.toml"):
        if (gw_repo / f).exists():
            shutil.copy2(gw_repo / f, gw_copy / f)

    temp = root / "tmp"
    temp.mkdir()
    env = {
        name: os.environ[name]
        for name in ("SystemRoot", "SystemDrive", "WINDIR", "ComSpec", "PATH", "PATHEXT",
                     "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS")
        if name in os.environ
    }
    env.update(
        TEMP=str(temp),
        TMP=str(temp),
        HOME=sandbox,
        USERPROFILE=sandbox,
        E2E_GATEWAY_REPO=str(gw_repo),
        E2E_AGENT_REPO=str(agent_repo),
        E2E_GATEWAY_PYTHON=str(gw_python),
        E2E_AGENT_PYTHON=str(agent_python),
    )

    if mode == "quick":
        rc1 = run_suite(
            "Agent quick (43 scenarios + turn policy)",
            [str(agent_python), "-I", "-B", "-X", "utf8", "-m", "pytest", "-p", "no:cacheprovider", "-q", "--tb=short",
             "tests/integration/test_quote_43_scenarios.py",
             "tests/integration/test_turn_effect_policy.py",
             *extra_args],
            agent_repo, env,
        )
        rc2 = run_suite(
            "Gateway quick (reconciliation + preview + recovery)",
            [str(gw_python), "-I", "-B", "-X", "utf8", "-m", "pytest", "-p", "no:cacheprovider", "-q", "--tb=short",
             "tests/unit/test_quotation_reconciliation.py",
             "tests/unit/test_quotation_preview_and_pagination.py",
             "tests/unit/test_quote_execution_recovery.py",
             *extra_args],
            gw_copy, env,
        )
        rc = rc1 or rc2
    else:
        rc1 = run_suite(
            "Agent quotation full (43 scenarios + multiline + v1 beta + turn policy + 5 bugs)",
            [str(agent_python), "-I", "-B", "-X", "utf8", "-m", "pytest", "-p", "no:cacheprovider", "-q", "--tb=short",
             "tests/integration/test_quote_43_scenarios.py",
             "tests/integration/test_quote_multiline_telegram.py",
             "tests/integration/test_quote_v1_beta_acceptance.py",
             "tests/integration/test_quote_multiline_contact_and_product.py",
             "tests/integration/test_turn_effect_policy.py",
             "tests/unit/test_quote_five_bugs_regression.py",
             *extra_args],
            agent_repo, env,
        )
        rc2 = run_suite(
            "Gateway quotation unit suite",
            [str(gw_python), "-I", "-B", "-X", "utf8", "-m", "pytest", "-p", "no:cacheprovider", "-q", "--tb=short",
             "tests/unit/test_quotation_reconciliation.py",
             "tests/unit/test_quotation_preview_and_pagination.py",
             "tests/unit/test_quote_execution_recovery.py",
             "tests/unit/test_quotation_pdf_review.py",
             "tests/unit/test_partner_parent_lookup.py",
             "tests/unit/test_quote_pdf_buttons.py",
             "tests/unit/test_quote_pdf_callback.py",
             "tests/unit/test_quote_approval_delivery.py",
             "tests/unit/test_quote_approval_sync.py",
             *extra_args],
            gw_copy, env,
        )
        rc3 = run_suite(
            "Dual-app Quotation E2E (Telegram -> Agent -> Gateway -> FakeOdoo)",
            [str(gw_python), "-I", "-B", "-X", "utf8", "-m", "pytest", "-p", "no:cacheprovider", "-v", "--tb=short",
             "tests/integration/test_quotation_chat_approval_e2e.py",
             *extra_args],
            gw_copy, env,
        )
        rc = rc1 or rc2 or rc3
sys.exit(rc)
'@

$extra = @()
if ($PytestArgs) {
    $extra = $PytestArgs -split '\s+'
}
$runner | & $gwPython -I -B -X utf8 - $gatewayRepo $AgentRepo $gwPython $agentPython $Mode @extra
exit $LASTEXITCODE
