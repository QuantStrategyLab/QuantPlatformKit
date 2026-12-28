# Strategy plugin observations

[The plugin API](../src/quant_platform_kit/common/strategy_plugins.py)
supports shadow signals. Producers supply artifacts. The consuming service
provides the configured mounts or notification targets and definitions.

`parse_strategy_plugin_mounts` and `parse_strategy_plugin_notification_targets`
handle the two configurations. Use the corresponding configured signal loader
to check compatibility and schema versions. A matching name alone cannot
authorize an allocation.

`attach_strategy_plugin_metadata` attaches observation data to a snapshot.
The runtime projection disables direct position control. Treat the original
payload as evidence only. A signal can inform a report or an alert. It cannot
enable a lane, change the approved portfolio weights or submit an order.

Keep routing credentials outside artifacts. Apply the
[notification policy](notification-routing-policy.md) when counting routine
observations or reporting failures.
