"""Post-deploy tasks owned by the accounts app."""

from common.post_deploy import PostDeployTask, register


def _sweep_email_bans() -> str:
    """Deactivate active accounts that an existing email ban covers under another spelling."""
    from accounts.service.global_ban_service import sweep_email_bans

    return f"Deactivated {sweep_email_bans()} account(s)."


def register_post_deploy_tasks() -> None:
    """Register the accounts post-deploy tasks. Called from ``AccountsConfig.ready``."""
    register(
        PostDeployTask(
            id="email-ban-variant-sweep",
            release="3.20.3",
            description=(
                "Deactivate active accounts that an existing email ban covers under another spelling of the address"
            ),
            run=_sweep_email_bans,
        )
    )
