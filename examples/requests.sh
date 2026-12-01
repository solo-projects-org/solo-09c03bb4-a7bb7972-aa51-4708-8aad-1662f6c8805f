#!/usr/bin/env bash
# 端到端试跑脚本:登记 → 试算 → 用图下线签发被退回 → 重新试算(减图)→ 签发
# → 退回方案恢复 → 无解示例 → 噪声方差标定(版本 / 增量留档 / 沿用上版)→
# 差图协方差批量查询(前减后、缺方差标未知、按版本续查)。
# 依赖:curl、jq。服务地址用 BASE 环境变量覆盖,默认 http://localhost:8000。
set -euo pipefail

BASE="${BASE:-http://localhost:8000}"
GRID_NAME="field-$(date +%s)"

say() { printf '\n\033[1m== %s ==\033[0m\n' "$*"; }

# 发起请求并打印 JSON 响应与 HTTP 状态码;响应体写入全局变量 RESP
req() {
  local method="$1" path="$2" body="${3:-}" out
  if [ -n "$body" ]; then
    out=$(curl -sS -w $'\n%{http_code}' -X "$method" "$BASE$path" \
      -H 'Content-Type: application/json' -d "$body")
  else
    out=$(curl -sS -w $'\n%{http_code}' -X "$method" "$BASE$path")
  fi
  CODE=$(echo "$out" | tail -n1)
  RESP=$(echo "$out" | sed '$d')
  echo "$RESP" | jq .
  echo "→ HTTP $CODE"
}

say "0. 健康检查 GET /health"
req GET /health

say "1. 建网格 POST /grids"
req POST /grids "{\"name\": \"$GRID_NAME\"}"
GRID=$(echo "$RESP" | jq -r .id)

say "2. 登记曝光 POST /grids/$GRID/exposures"
req POST "/grids/$GRID/exposures" '{"labels": ["E1", "E2", "E3"]}'

say "3. 登记原片与旧叠加图 POST /grids/$GRID/images"
req POST "/grids/$GRID/images" '{"name": "orig-e1", "kind": "original", "weights": {"E1": 1}}'
req POST "/grids/$GRID/images" '{"name": "orig-e2", "kind": "original", "weights": {"E2": 1}}'
req POST "/grids/$GRID/images" '{"name": "orig-e3", "kind": "original", "weights": {"E3": 1}}'
req POST "/grids/$GRID/images" '{"name": "stack-old", "kind": "stack", "weights": {"E1": 1, "E2": 1, "E3": 1}}'
OLD=$(echo "$RESP" | jq -r .id)

say "4. 试算:旧图剔除坏曝光 E2 POST /grids/$GRID/reconstructions"
req POST "/grids/$GRID/reconstructions" "{\"old_image_id\": $OLD, \"bad_exposures\": [\"E2\"]}"
PLAN=$(echo "$RESP" | jq -r .id)

say "5. 用图 orig-e1 下线 PATCH /images/{id}"
USED=$(curl -sS "$BASE/plans/$PLAN" | jq -r '.terms[0].image_id')
req PATCH "/images/$USED" '{"readable": false}'

say "6. 签发方案 POST /plans/$PLAN/issue(用图已下线,预期 409 退回重算)"
req POST "/plans/$PLAN/issue"

say "7. 重新试算(预期改用减图:stack-old - orig-e2)"
req POST "/grids/$GRID/reconstructions" "{\"old_image_id\": $OLD, \"bad_exposures\": [\"E2\"]}"
PLAN2=$(echo "$RESP" | jq -r .id)

say "8. 签发新方案(无关图 orig-e1 已下线,预期仍 200)"
req POST "/plans/$PLAN2/issue"

say "9. orig-e1 重新上线后签发原方案(退回的方案可恢复,预期 200)"
req PATCH "/images/$USED" '{"readable": true}'
req POST "/plans/$PLAN/issue"

say "10. 无解示例:含 E1 的图全部下线后试算(预期 422 无法重建)"
req PATCH "/images/$USED" '{"readable": false}'
req PATCH "/images/$OLD" '{"readable": false}'
req POST "/grids/$GRID/reconstructions" "{\"old_image_id\": $OLD, \"bad_exposures\": [\"E2\"]}"

# ------------------------------------------------------------ 噪声方差标定
# 联合拟合同一网格的多张差图:分几次取协方差,必须用同一版标定。
say "11. 批量登记噪声方差 POST /grids/$GRID/calibrations(版本 1)"
req POST "/grids/$GRID/calibrations" \
  '{"entries": [{"exposure": "E1", "variance": "0.25"}, {"exposure": "E2", "variance": "1.5"}]}'

say "12. 仅更正 E2 的方差(版本 2,只为变化项留档)"
req POST "/grids/$GRID/calibrations" \
  '{"entries": [{"exposure": "E1", "variance": "0.25"}, {"exposure": "E2", "variance": "2.25"}]}'

say "13. 整批无变化时沿用上版(预期 200,版本仍为 2)"
req POST "/grids/$GRID/calibrations" \
  '{"entries": [{"exposure": "E2", "variance": "2.25"}]}'

say "14. 确认标定版本 1 仍保留旧值 GET /grids/$GRID/calibrations/1"
req GET "/grids/$GRID/calibrations/1"

say "15. 差图协方差:一次查多项,同图号即方差 POST /grids/$GRID/covariances"
# D1 = stack-old - orig-e2(前减后);D2 = stack-old - orig-e1。已不可读状态
# 不影响协方差查询(它只依赖登记权重)。缺 E3 方差 → 受影响项未知,其余照常给值。
D1_FRONT=$OLD; D1_BACK=$(curl -sS "$BASE/grids/$GRID/images" | jq -r '.images[] | select(.name=="orig-e2") | .id')
D2_FRONT=$OLD; D2_BACK=$(curl -sS "$BASE/grids/$GRID/images" | jq -r '.images[] | select(.name=="orig-e1") | .id')
req POST "/grids/$GRID/covariances" "{
  \"items\": [
    {\"first\": {\"front_image_id\": $D1_FRONT, \"back_image_id\": $D1_BACK},
     \"second\": {\"front_image_id\": $D1_FRONT, \"back_image_id\": $D1_BACK}},
    {\"first\": {\"front_image_id\": $D1_FRONT, \"back_image_id\": $D1_BACK},
     \"second\": {\"front_image_id\": $D2_FRONT, \"back_image_id\": $D2_BACK}}
  ],
  \"version\": 2
}"

say "16. 补录 E3 方差后,按版本 3 续查同一批协方差(未知项应变为已知)"
req POST "/grids/$GRID/calibrations" '{"entries": [{"exposure": "E3", "variance": "0.75"}]}'
req POST "/grids/$GRID/covariances" "{
  \"items\": [
    {\"first\": {\"front_image_id\": $D1_FRONT, \"back_image_id\": $D1_BACK},
     \"second\": {\"front_image_id\": $D1_FRONT, \"back_image_id\": $D1_BACK}}
  ]
}"

say "试跑完成"
