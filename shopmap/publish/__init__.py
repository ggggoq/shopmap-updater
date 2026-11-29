"""发布执行包：三平台（淘宝光合 / 抖音抖店挂车 / 小红书）的发布内核。

模块分工：
    rowstore       分发主表的读写适配（按列名取值、写回并独立读回核对）
    platforms      各平台的参数构造 + 发布后反查
    mpau_runner    跑 mpau 命令并收日志
    guanghe_lookup 光合作品管理只读反查
    goods_resolver 抖店商品按名称+货号解析（闸2，默认关）
    doudian_hangche 抖店「挂车短视频」发布器
    executor       行级编排：查表 → 校验 → 执行 → 反查 → 写回

外部依赖（不在 exe 里，必须先装好）：
    mpau（multi-platform-auto-upload，含各平台账号 cookie）、ffmpeg。
"""
