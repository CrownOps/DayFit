"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { useAuth } from "@/lib/auth";
import { usersApi } from "@/lib/resources";
import { ApiError } from "@/lib/api";
import { Button, Card, ErrorAlert, Input, Label, Spinner } from "@/components/ui";
import { FullLogo } from "@/components/Logo";

export default function OnboardingPage() {
  const { user, loading, refresh } = useAuth();
  const router = useRouter();

  const [teamCode, setTeamCode] = useState("");
  const [apiToken, setApiToken] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!loading && !user) router.replace("/login");
  }, [user, loading, router]);

  // Prefill the team code from the invite-assigned team_id.
  useEffect(() => {
    if (user?.team_id) setTeamCode(user.team_id);
  }, [user?.team_id]);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setSaving(true);
    setError(null);
    try {
      await usersApi.completeOnboarding(teamCode.trim(), apiToken.trim());
      await refresh();
      router.replace("/snippets");
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "저장에 실패했습니다");
    } finally {
      setSaving(false);
    }
  }

  async function skip() {
    router.replace("/today");
  }

  if (loading || !user) {
    return (
      <div className="flex-1 grid place-items-center">
        <Spinner className="h-8 w-8" />
      </div>
    );
  }

  return (
    <div className="flex-1 grid place-items-center p-6">
      <div className="w-full max-w-md">
        <div className="flex flex-col items-center mb-6">
          <FullLogo width={220} />
        </div>

        <Card className="space-y-4">
          <div>
            <h1 className="text-lg font-semibold text-text-primary">팀 연동 설정</h1>
            <p className="text-sm text-text-secondary mt-1">
              데일리 스니펫과 팀 헬스체크를 팀과 함께 보려면 팀 코드를 입력하세요.
              먼저 본인 기록이 보이고, 팀 전체 기록도 함께 볼 수 있습니다.
            </p>
          </div>

          <form onSubmit={submit} className="space-y-4">
            <div>
              <Label htmlFor="team">팀 코드</Label>
              <Input
                id="team"
                value={teamCode}
                onChange={(e) => setTeamCode(e.target.value)}
                placeholder="예: 78I8M9OE"
                required
              />
              <p className="text-xs text-text-tertiary mt-1">
                CrownOps 팀 코드입니다. (초대 시 지정된 값이 자동 입력됩니다)
              </p>
            </div>
            <div>
              <Label htmlFor="token">GCS Pulse API 토큰 (선택)</Label>
              <Input
                id="token"
                type="password"
                value={apiToken}
                onChange={(e) => setApiToken(e.target.value)}
                placeholder="API_TOKEN"
              />
              <p className="text-xs text-text-tertiary mt-1">
                회의실 예약에만 쓰입니다. 나중에 설정에서 등록해도 됩니다. 서버에 암호화되어 저장됩니다.
              </p>
            </div>

            <ErrorAlert>{error}</ErrorAlert>

            <div className="flex items-center justify-between pt-1">
              <button
                type="button"
                onClick={skip}
                className="text-sm text-text-tertiary hover:text-text-secondary"
              >
                나중에 하기
              </button>
              <Button type="submit" disabled={saving || !teamCode.trim()}>
                {saving ? <Spinner className="h-4 w-4 border-white/40 border-t-white" /> : "연동하고 시작"}
              </Button>
            </div>
          </form>
        </Card>
      </div>
    </div>
  );
}
