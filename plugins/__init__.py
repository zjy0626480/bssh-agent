"""plugins：能力插件目录。

每个插件只做一件事，通过 PLUGIN 契约被 core.registry 动态加载：
    NAME     插件名（与 config.plugins.enabled 对应）
    setup(settings)        可选，注入配置
    tools()  -> [ToolSpec] 必须
    HOOKS    -> {name: fn} 可选

插件里可以用第三方包（requests / lxml / playwright），core 不允许。
"""
