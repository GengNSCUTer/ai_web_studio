# BFCL v4 内存模拟器

来自 Gorilla 项目[固定版本的工具实现](https://github.com/ShishirPatil/gorilla/tree/6ea57973c7a6097fd7c5915698c54c17c5b1b6c8/berkeley-function-call-leaderboard/bfcl_eval/eval_checker/multi_turn_eval/func_source_code)，按上游 [Apache License 2.0](LICENSE) 保留许可。

`gorilla_file_system.py` 和 `vehicle_control.py` 只用于离线或隔离评测。删去长上下文数据及分支、无用导入、时间戳、部分未调用的辅助函数和说明。保留上游的短上下文初始化、函数行为、返回值和内存状态。工具名中的文件操作、车辆动作及天气查询均为模拟，没有宿主文件、车辆或外部服务接口。原题、参考答案和函数说明按[评测文档](../../docs/evaluation.md)单独下载，不在此处分发。
