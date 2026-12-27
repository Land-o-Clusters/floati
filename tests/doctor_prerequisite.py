"""Name the real installed Doctor's trust failure without excusing any finding."""


def doctor_prerequisite(report):
    for finding in report.get("evidence", {}).get("findings", []):
        if (finding.get("code") == "effect_reconciliation_interpreter_trust"
                and finding.get("severity") == "warning"):
            observed = finding.get("interpreter_trust", {})
            if observed.get("component_uid") not in (None, 0):
                return (
                    "doctor_requires_root_owned_interpreter_path: "
                    f"{observed.get('failing_component')} has UID {observed['component_uid']}. "
                    "Use a Python installation whose interpreter and parent directories are owned by root."
                )
    return ""
