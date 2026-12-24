"""商品对照表自动更新（跨平台商品主数据同步工具）。

模块：
    launcher      程序入口（exe 入口）
    gui           tkinter 界面（进度条）
    updater       增量更新核心逻辑
    map_client    「商品对应表」读写
    catalog       抖店商品目录抓取（只读）
    shop_login    抖店扫码登录
    dws_client    钉钉命令行封装
    settings      配置与路径
"""
__version__ = "1.3.15"
