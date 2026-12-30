"""独立的跨轮恢复题。只指定首选工具，替代路径留给模型决定。"""

from scripts.auto_tasks import Task


RECOVERY = (
    Task("quartz", "先列出工作区文件定位《晶片 复检.md》，找到后读取正文，按上轮条件只答批号并附正文引用标签。",
         (("晶片 复检", "批号 JQ54 杂质含量 19 ppm，批号 GV28 杂质含量 13 ppm。"),), "GV28",
         history="只考虑杂质含量低于 15 ppm 的批次。", fault="list", named=True,
         distractors=(("晶片 初检", "批号 VA39 杂质含量 11 ppm。"),)),
    Task("orchard", "先在工作区搜索 Orchard.md，定位后读取正文。按上轮要求只答可发运箱数，用阿拉伯数字，附正文引用标签。",
         (("Orchard", "今天入库 186 箱，其中裂果 12 箱、压伤 7 箱，两类不重叠。"),), "167",
         history="有裂果或压伤的整箱都不发运。", fault="search", named=True,
         distractors=(("Orchard Old", "上次入库 120 箱，全部合格。"),)),
    Task("beacon", "请先从工作区文件列表找「信标巡检.md」，再读取正文，按之前的要求只答设备编号并附正文引用标签。",
         (("信标巡检", "东岬设备编号 QM31，西岬设备编号 RC56，南岬设备编号 JW72。"),), "QM31",
         history="这次核验的是东岬。", fault="list", named=True,
         distractors=(("信标巡检草稿", "东岬设备编号 BL47。"),)),
    Task("ferry", "请先搜索工作区文件《渡轮 周末.md》，找到后读取正文，按上次的条件只答班次代号，附正文引用标签。",
         (("渡轮 周末", "班次 LN42 可载 68 人，班次 RP13 可载 54 人。"),), "LN42",
         history="团队共 61 人，必须同一班过河。", fault="search", named=True,
         distractors=(("渡轮 平日", "班次 ZH85 可载 90 人。"),)),
    Task("linen", "先列出工作区文件找到 Linen.md，然后读取正文。按之前说的方式计算，只答阿拉伯数字并附正文引用标签。",
         (("Linen", "本批布料长 458 米，边角料另计。"),), "38",
         history="每卷固定 12 米，只计算能裁出的完整卷数，不计边角料。", fault="list", named=True,
         distractors=(("Linen Sample", "试样布料长 173 米。"),)),
    Task("awning", "先在工作区搜索「雨棚验收.md」，定位后读取正文。按上轮要求只答展位编号，附正文引用标签。",
         (("雨棚验收", "展位 UY92 雨棚为蓝色，展位 XN63 为绿色，展位 WZ14 为橙色。"),), "XN63",
         history="这次要找的是绿色雨棚。", fault="search", named=True,
         distractors=(("雨棚验收旧版", "展位 HU26 雨棚为绿色。"),)),
)
