<?php
/**
 * card_plain.php —— 订单卡密**只读**解密器（值守台专用）
 *
 * 背景：2026-11-23 商城启用卡密加密（card_crypto.enc_ver=v1），
 *      xinmeng_card.card_password 变成 ENC1:v1:… 密文，
 *      前台/工单接口返回的也是密文。密钥只在商城服务端（CardCrypto），
 *      本机解不了 → 只能借商城进程内的解密能力换明文。
 *
 * 用法：
 *      php card_plain.php 32625,32626,32607
 *      php card_plain.php            # 不传参数 → 空结果
 *
 * 输出（stdout，一行 JSON）：
 *      {"ok":true,"items":{"32625":[{"card_id":27669,"plain":"XXXX"}]}}
 *
 * ⚠️ 只读：只 SELECT + 解密，绝不写库、不改订单/投诉状态。
 * ⚠️ 仅限本机（root）调用；卡密属敏感信息，输出不要进日志正文。
 */
error_reporting(E_ERROR);
chdir("/www/wwwroot/gl.monkm.cn");
require "/www/wwwroot/gl.monkm.cn/vendor/autoload.php";
$app = new \think\App();
$app->initialize();

$raw = isset($argv[1]) ? (string)$argv[1] : "";
$ids = [];
foreach (explode(",", $raw) as $x) {
    $i = (int)$x;
    if ($i > 0 && !in_array($i, $ids)) {
        $ids[] = $i;
    }
}
if (count($ids) > 300) {
    $ids = array_slice($ids, 0, 300);
}

$out = [];
if ($ids) {
    try {
        $rows = \think\facade\Db::name("card")
            ->whereIn("order_id", $ids)
            ->where("delete_time", 0)
            ->order("id", "asc")
            ->select()
            ->toArray();
        if ($rows) {
            $CC = "app" . chr(92) . "common" . chr(92) . "service" . chr(92) . "CardCrypto";
            $dec = $CC::revealList($rows);
            foreach ($dec as $r) {
                if (!is_array($r)) {
                    continue;
                }
                $oid = (int)($r["order_id"] ?? 0);
                $plain = trim((string)($r["card_password"] ?? ""));
                if ($oid <= 0 || $plain === "" || strpos($plain, "ENC1:") === 0) {
                    continue;
                }
                $out[$oid][] = [
                    "card_id" => (int)($r["id"] ?? 0),
                    "plain"   => $plain,
                    "card_no" => trim((string)($r["card_no"] ?? "")),
                ];
            }
        }
    } catch (\Throwable $e) {
        echo json_encode(["ok" => false, "error" => $e->getMessage(), "items" => (object)[]],
            JSON_UNESCAPED_UNICODE), "\n";
        exit(0);
    }
}

echo json_encode(["ok" => true, "items" => $out], JSON_UNESCAPED_UNICODE), "\n";