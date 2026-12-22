# Bundled algorithm sources

These source files are included so MalodyVMetrics works from a clean checkout. The runtime reads them in place.

`nonebot_plugin_rework` contains the Fixed Density implementation and the 4K pattern parser and classifier used by the Node worker. It was copied from the authorized source tree at commit `16b27f10d485da21c40a93985801ba9ac6a82009`. Upstream project: https://github.com/Nick2357111/nonebot-plugin-for-osumania4k

`nonebot_plugin_osumania_toolkit` contains the osu! parser, replay matcher, Baka scorer, and osu! ruleset template used by the backend. It was copied from commit `ba5b28d95956d04828fb104c68d1808948fc6395` of https://github.com/LeoBlackMT/nonebot-plugin-osumania-toolkit. The included source is MIT-licensed. See `nonebot_plugin_osumania_toolkit/LICENSE`.
