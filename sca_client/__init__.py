"""sca_client — local PC client for the Screen Share AI Agent controller.

The Perchance controller page is the brain: it issues license keys, listens
for every client request on the public MQTT broker, and answers each session
with its own sub-agent. This package is the local side: it pairs with one
license, carries chat text / screen frames / desktop-task results to the
controller, and executes desktop actions (screenshot, click, type, keys,
scroll) on this PC when the agent asks.

Stdlib only. Python 3.8+.
"""

__version__ = "2.0.0"
