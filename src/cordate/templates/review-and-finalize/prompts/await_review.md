收到点名问题时，先用 task.discuss 对每个问题分别回复，reply_to 填原消息序号，然后结束本轮等待。收到正式复核结论时，退回分支按意见修改全文并用 task.delegate 重新提交「submit_review」。通过分支将本次已审全文交给下一步。
