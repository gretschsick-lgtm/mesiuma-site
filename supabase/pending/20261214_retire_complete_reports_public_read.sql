-- 【未適用・提案】コンプリート廃止: 公開 anon キーから complete_reports を読めないようにする。
-- 適用は本番 DB 変更のため、承認後に Supabase SQL Editor 等で実施する（このリポジトリでは自動適用しない）。
-- 事前確認: 現在の権限/ポリシー
--   select grantee, privilege_type from information_schema.role_table_grants where table_name = 'complete_reports';
--   select policyname, roles, cmd from pg_policies where tablename = 'complete_reports';
-- service_role（収集・管理スクリプト）は RLS をバイパスするため影響しない。データは削除しない。
begin;
alter table public.complete_reports enable row level security;
revoke select, insert, update, delete on public.complete_reports from anon, authenticated;
commit;
-- ロールバック: grant select on public.complete_reports to anon, authenticated; （元の公開読み取り状態に戻す）
