# 离线盲测预注册

基线 ed3d63d。两名出题助手独立启动，只提供同一份演示指南和标注规范，不共享任务历史。共用本机文件系统，未做物理访问隔离。只使用手写虚构对话。诊断集允许开卷调试，最终集在候选代码提交后才开封。均不进入检索或服务端评测默认数据。

- 每组使用独立会话，客户只发送 q 和服务端生成的 conv_id。通过真实离线 /chat 路由连续回放，发生 HTTP 错误时本轮和该会话后续轮计失败，不重置重试。
- 主指标为全部轮次严格通过率。正文须满足全部 must 正则且不命中 avoid，升级和实际建单须一致。如出题人标注主题或来源，还须逐项一致。答案中资料尾注不用于事实匹配。整段全部通过单列。另列四组、从第六轮起的表现和失败项（可重叠）。
- 对照已有两份金融样本、业务核验和连续对话、同卷先前问题，最终卷另比对诊断问题。统一兼容字符和大小写，去除标点空白。相同文本，或至少八字符、长度差不超过当前问题四分之一且 SequenceMatcher 比例至少 0.88 的轮次标记重合。去重分数只作补充，不删除题目或截断上下文。这不排除语义近似。
- 两版同一评分器和原始试卷。先冻结候选，再比较最终集。结果不理想也不换题、不改权重、不用最终题进行本轮调参。披露后转作公开回归材料，下轮需重新留出。规则核验不等于人工盲评或真实客户准确率。

## 已公开试卷的复现

本轮预注册见 2c3f4c6，摘要及首个请求前的客户端请求头修正见 83e2776，候选冻结于 9db9d14。公开后仅变更摘要清单中的路径。现在两份题目均已可见，只能作为回归集使用。不要将题目复制到知识库或把预期标签传给客服。下轮从未接触本轮题目和实现的新出题上下文开始，先固定能力分布和失败判据，再记录新的摘要。

仓库根目录，使用已安装离线依赖的 .venv。下方脚本在新建的临时目录回放两个版本。输出为脱敏 JSON，目录权限由 mktemp 限制。历史版本需在本地 Git 中可用。若只评当前工作树，省略 --checkout 即可。每次输出用新文件名。

```bash
set -e
shasum -a 256 -c docs/blind-inputs.sha256
work=$(mktemp -d)
echo "$work"
for version in ed3d63d 9db9d14; do
    mkdir "$work/$version"
    git archive "$version" agents api core mcp memory monitor evaluation skills frontend/console frontend/dist data/demo_docs | tar -xf - -C "$work/$version"
    while read -r digest input; do
        set --
        if [ "$input" = data/eval/blind/final.json ]; then
            set -- --prior data/eval/blind/diagnostic.json
        fi
        env -i PATH="$PATH" HOME="$HOME" CREDITLIFE_OFFLINE=1 .venv/bin/python scripts/blind_eval.py \
            "$input" --sha256 "$digest" --checkout "$work/$version" "$@" \
            --output "$work/$version-$(basename "$input")"
    done < docs/blind-inputs.sha256
done
```

退出码 0 表示回放成功，可包含业务失分。HTTP 错误会产生 transport 失败并以非零码退出。对照时先核对 sha256，再按会话 id 与 turn 逐条检查，分组按整段的主场景划分。保留原始分数，单列漏拦、误拒、含糊回答与评分误差。主指标不覆盖延迟、真实身份核验或银行系统中的交易行为。
