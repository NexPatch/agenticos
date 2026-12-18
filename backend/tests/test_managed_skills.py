"""Managed skills - installed from an outside source and read-only here.

A skill whose `managed_by` names its source belongs to that source: nobody but
a managed writer (`MANAGED_SKILLS_WRITERS`) may change, share or delete it, an
owner included, and an agent's edit to it never becomes a proposal. Reading it,
binding it to agents and copying it stay open, and the refusal says where a
change can be proposed instead.
"""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.config import Settings, settings
from app.core.exceptions import AuthorizationError, NotFoundError, SkillManagedError
from app.core.permissions import AuthContext, OrgRoleName, Perm
from app.db.models.resource_grant import Visibility
from app.db.models.skill import Skill
from app.repositories.skill import SkillKey
from app.schemas.skill import SkillRead, SkillUpdate
from app.services.access import (
    SKILL,
    accessible_ids,
    ensure_skill_writable,
    managed_skill_writer,
    resolve_access,
)
from app.services.skill_library import LibrarySkill
from app.services.skill_proposal import SkillProposalService
from app.services.skill_sections import by_origin
from app.services.skill_versions import SkillVersionService
from app.services.skill_workspace import SkillChange
from app.services.skills import LibraryRefresh, SkillService, _refresh_plan

pytestmark = [pytest.mark.anyio, pytest.mark.security]

WRITER = "setup@example.com"
SOURCE = "NexPatch/skills@v0.10.0"
ISSUE = "https://github.com/NexPatch/skills/issues/new?title=belege-abgleich"
REFUSED_ROLES = [OrgRoleName.OWNER, OrgRoleName.ADMIN, OrgRoleName.BUILDER, OrgRoleName.MEMBER]


def _ctx(role: str = OrgRoleName.OWNER, *, org_id=None, user_id=None) -> AuthContext:
    return AuthContext(
        user_id=user_id or uuid.uuid4(),
        organization_id=org_id or uuid.uuid4(),
        role=role,
    )


def _managed(ctx: AuthContext, *, managed_by: str | None = SOURCE) -> Skill:
    """An org-wide skill another account owns, managed in `managed_by` unless None."""
    return Skill(
        id=uuid.uuid4(),
        organization_id=ctx.organization_id,
        owner_user_id=uuid.uuid4(),
        name="belege-abgleich",
        description="Matches bank transactions with their receipts.",
        content="# Belege",
        category=None,
        visibility=Visibility.ORG.value,
        version=1,
        resources=[],
        manifest_metadata={},
        managed_by=managed_by,
        managed_source_url="https://github.com/NexPatch/skills/tree/v0.10.0/agents/belege-abgleich",
        managed_issue_url=ISSUE if managed_by else None,
    )


def _db():
    db = MagicMock()
    db.flush = AsyncMock()
    db.refresh = AsyncMock()
    db.execute = AsyncMock()
    db.execute.return_value.scalar_one_or_none.return_value = None
    return db


@pytest.fixture
def writers(monkeypatch: pytest.MonkeyPatch) -> None:
    """`WRITER` is the deployment's one managed writer."""
    monkeypatch.setattr(settings, "MANAGED_SKILLS_WRITERS", f" {WRITER.upper()} , ")


def _as_user(email: str):
    """The account `managed_skill_writer` looks up, with this address."""
    user = MagicMock()
    user.email = email
    return patch("app.services.access.user_repo.get_by_id", new=AsyncMock(return_value=user))


class TestTheSetting:
    def test_writers_are_case_folded_and_blanks_dropped(self):
        assert Settings(MANAGED_SKILLS_WRITERS=" A@x.org,,b@X.org ").managed_skills_writers == {
            "a@x.org",
            "b@x.org",
        }

    def test_nobody_is_a_writer_by_default(self):
        assert Settings().managed_skills_writers == frozenset()


class TestWhoIsAWriter:
    async def test_the_listed_account_is_one(self, writers):
        with _as_user(WRITER):
            assert await managed_skill_writer(_db(), _ctx())

    async def test_an_owner_who_is_not_listed_is_not(self, writers):
        with _as_user("owner@example.com"):
            assert not await managed_skill_writer(_db(), _ctx())

    async def test_without_writers_nobody_is_one(self):
        lookup = AsyncMock()
        with patch("app.services.access.user_repo.get_by_id", new=lookup):
            assert not await managed_skill_writer(_db(), _ctx())
        lookup.assert_not_awaited()

    async def test_an_agent_principal_never_is(self, writers):
        ctx = AuthContext(user_id=None, organization_id=uuid.uuid4(), role=OrgRoleName.OWNER)
        assert not await managed_skill_writer(_db(), ctx)


class TestTheAccessLayer:
    @pytest.mark.parametrize("role", REFUSED_ROLES)
    async def test_no_role_may_edit_a_managed_skill(self, writers, role):
        ctx = _ctx(role)
        skill = _managed(ctx)
        with _as_user("someone@example.com"):
            assert not await resolve_access(
                _db(), ctx, skill, Perm.SKILLS_EDIT, resource_type=SKILL
            )

    async def test_everyone_who_could_read_it_still_reads_it(self, writers):
        ctx = _ctx(OrgRoleName.MEMBER)
        with _as_user("someone@example.com"):
            assert await resolve_access(
                _db(), ctx, _managed(ctx), Perm.SKILLS_VIEW, resource_type=SKILL
            )

    async def test_the_writer_may_edit_it(self, writers):
        ctx = _ctx(OrgRoleName.OWNER)
        with _as_user(WRITER):
            assert await resolve_access(
                _db(), ctx, _managed(ctx), Perm.SKILLS_EDIT, resource_type=SKILL
            )

    async def test_an_unmanaged_skill_is_untouched(self, writers):
        ctx = _ctx(OrgRoleName.OWNER)
        lookup = AsyncMock()
        with patch("app.services.access.user_repo.get_by_id", new=lookup):
            assert await resolve_access(
                _db(), ctx, _managed(ctx, managed_by=None), Perm.SKILLS_EDIT, resource_type=SKILL
            )
        lookup.assert_not_awaited()

    async def test_an_agent_principal_with_an_edit_grant_is_refused(self, writers):
        ctx = _ctx()
        skill = _managed(ctx)
        agent = AuthContext(
            user_id=None,
            organization_id=ctx.organization_id,
            role=OrgRoleName.MEMBER,
            principal_agent_id=uuid.uuid4(),
            agent_grants=frozenset({("skill", skill.id, "edit")}),
        )
        assert not await resolve_access(_db(), agent, skill, Perm.SKILLS_EDIT, resource_type=SKILL)

    async def test_the_batch_check_leaves_managed_skills_out(self, writers):
        ctx = _ctx(OrgRoleName.OWNER)
        managed, own = _managed(ctx), _managed(ctx, managed_by=None)
        with _as_user("owner@example.com"):
            editable = await accessible_ids(
                _db(), ctx, [managed, own], Perm.SKILLS_EDIT, resource_type=SKILL
            )
        assert editable == {own.id}

    async def test_the_refusal_names_the_source_and_where_to_propose(self, writers):
        ctx = _ctx()
        skill = _managed(ctx)
        with _as_user("owner@example.com"), pytest.raises(SkillManagedError) as refused:
            await ensure_skill_writable(_db(), ctx, skill)
        assert refused.value.status_code == 403
        assert refused.value.code == "SKILL_MANAGED"
        assert SOURCE in refused.value.message
        assert ISSUE in refused.value.message
        assert (refused.value.details or {}).get("managed_issue_url") == ISSUE


class TestEveryWritePathIsRefused:
    """The service entry points each write goes through answer 403, not 404."""

    @pytest.mark.parametrize("role", REFUSED_ROLES)
    async def test_get_for_editing_refuses(self, writers, role):
        ctx = _ctx(role)
        skill = _managed(ctx)
        with (
            _as_user("someone@example.com"),
            patch("app.services.skills.skill_repo.get", new=AsyncMock(return_value=skill)),
            pytest.raises(SkillManagedError),
        ):
            await SkillService(_db()).get(ctx, skill.id, perm=Perm.SKILLS_EDIT)

    async def test_get_for_reading_still_answers(self, writers):
        ctx = _ctx(OrgRoleName.MEMBER)
        skill = _managed(ctx)
        with (
            _as_user("someone@example.com"),
            patch("app.services.skills.skill_repo.get", new=AsyncMock(return_value=skill)),
        ):
            assert await SkillService(_db()).get(ctx, skill.id) is skill

    async def test_a_skill_the_caller_cannot_read_stays_not_found(self, writers):
        ctx = _ctx(OrgRoleName.MEMBER)
        skill = _managed(ctx)
        skill.visibility = Visibility.PRIVATE.value
        with (
            _as_user("someone@example.com"),
            patch("app.services.skills.skill_repo.get", new=AsyncMock(return_value=skill)),
            patch(
                "app.services.access.resource_grant_repo.get_level",
                new=AsyncMock(return_value=None),
            ),
            pytest.raises(NotFoundError),
        ):
            await SkillService(_db()).get(ctx, skill.id, perm=Perm.SKILLS_EDIT)

    @pytest.mark.parametrize("role", REFUSED_ROLES)
    async def test_versions_forks_and_checks_refuse(self, writers, role):
        """`skill_for` gates restoring, forking, merging, improving and checking."""
        ctx = _ctx(role)
        skill = _managed(ctx)
        with (
            _as_user("someone@example.com"),
            patch("app.services.skill_versions.skill_repo.get", new=AsyncMock(return_value=skill)),
            pytest.raises(SkillManagedError),
        ):
            await SkillVersionService(_db()).skill_for(ctx, skill.id, Perm.SKILLS_EDIT)

    async def test_an_update_writes_nothing(self, writers):
        ctx = _ctx()
        skill = _managed(ctx)
        update = AsyncMock()
        with (
            _as_user("owner@example.com"),
            patch("app.services.skills.skill_repo.get", new=AsyncMock(return_value=skill)),
            patch("app.services.skills.skill_repo.update", new=update),
            pytest.raises(SkillManagedError),
        ):
            await SkillService(_db()).update(ctx, skill.id, SkillUpdate(content="# Mine now"))
        update.assert_not_awaited()

    async def test_a_delete_deletes_nothing(self, writers):
        ctx = _ctx()
        skill = _managed(ctx)
        delete = AsyncMock()
        with (
            _as_user("owner@example.com"),
            patch("app.services.skills.skill_repo.get", new=AsyncMock(return_value=skill)),
            patch("app.services.skills.skill_repo.delete", new=delete),
            pytest.raises(SkillManagedError),
        ):
            await SkillService(_db()).delete(ctx, skill.id)
        delete.assert_not_awaited()

    async def test_a_file_upload_writes_nothing(self, writers):
        ctx = _ctx()
        skill = _managed(ctx)
        with (
            _as_user("owner@example.com"),
            patch("app.services.skills.skill_repo.get", new=AsyncMock(return_value=skill)),
            pytest.raises(SkillManagedError),
        ):
            await SkillService(_db()).add_resource(
                ctx, skill.id, name="notes.md", description=None, content="mine"
            )


class TestMarkingASkill:
    async def test_only_a_writer_marks_one_at_creation(self, writers):
        create = AsyncMock()
        with (
            _as_user("owner@example.com"),
            patch("app.services.skills.skill_repo.get_by_name", new=AsyncMock(return_value=None)),
            patch("app.services.skills.skill_repo.create", new=create),
            pytest.raises(AuthorizationError),
        ):
            await SkillService(_db()).create(
                _ctx(), name="refunds", description="x", content="", managed_by=SOURCE
            )
        create.assert_not_awaited()

    async def test_the_writer_creates_a_managed_skill(self, writers):
        ctx = _ctx()
        created = _managed(ctx)
        create = AsyncMock(return_value=created)
        with (
            _as_user(WRITER),
            patch("app.services.skills.skill_repo.get_by_name", new=AsyncMock(return_value=None)),
            patch("app.services.skills.skill_repo.create", new=create),
            patch("app.services.skills.record_audit", new=AsyncMock()),
            patch.object(SkillVersionService, "record_main", new=AsyncMock()),
        ):
            await SkillService(_db()).create(
                ctx,
                name="belege-abgleich",
                description="x",
                content="",
                visibility=Visibility.ORG,
                managed_by=SOURCE,
                managed_issue_url=ISSUE,
            )
        assert create.call_args.kwargs["managed_by"] == SOURCE
        assert create.call_args.kwargs["managed_issue_url"] == ISSUE

    async def test_nobody_else_marks_an_existing_skill(self, writers):
        ctx = _ctx()
        skill = _managed(ctx, managed_by=None)
        update = AsyncMock()
        with (
            _as_user("owner@example.com"),
            patch("app.services.skills.skill_repo.get", new=AsyncMock(return_value=skill)),
            patch("app.services.skills.skill_repo.update", new=update),
            pytest.raises(AuthorizationError),
        ):
            await SkillService(_db()).update(ctx, skill.id, SkillUpdate(managed_by=SOURCE))
        update.assert_not_awaited()

    async def test_the_writer_updates_a_managed_skill(self, writers):
        ctx = _ctx()
        skill = _managed(ctx)
        update = AsyncMock(return_value=skill)
        with (
            _as_user(WRITER),
            patch("app.services.skills.skill_repo.get", new=AsyncMock(return_value=skill)),
            patch("app.services.skills.skill_repo.update", new=update),
            patch("app.services.skills.record_audit", new=AsyncMock()),
            patch.object(SkillVersionService, "record_main", new=AsyncMock()),
            patch.object(SkillService, "_changed", new=AsyncMock()),
        ):
            await SkillService(_db()).update(
                ctx,
                skill.id,
                SkillUpdate(content="# Belege v2", managed_by="NexPatch/skills@v0.11.0"),
            )
        assert update.call_args.kwargs["update_data"] == {
            "content": "# Belege v2",
            "managed_by": "NexPatch/skills@v0.11.0",
        }


class TestAgentProposals:
    async def test_an_agent_s_edit_to_a_managed_skill_is_not_recorded(self, writers):
        ctx = _ctx()
        managed, own = _managed(ctx), _managed(ctx, managed_by=None)
        own.name = "refunds"
        changes = [
            SkillChange(
                name=skill.name,
                skill_id=skill.id,
                base_version=1,
                base_version_id=None,
                description=skill.description,
                content="# Edited by the agent",
                resources={},
            )
            for skill in (managed, own)
        ]
        create = AsyncMock(return_value=MagicMock(name="proposal"))
        audit = AsyncMock()
        with (
            patch(
                "app.services.skill_proposal.skill_repo.get_many",
                new=AsyncMock(return_value={managed.id: managed, own.id: own}),
            ),
            patch(
                "app.services.skill_proposal.skill_version_repo.get_versions",
                new=AsyncMock(return_value={}),
            ),
            patch(
                "app.services.skill_proposal.skill_proposal_repo.replace_pending",
                new=AsyncMock(return_value=None),
            ),
            patch("app.services.skill_proposal.skill_proposal_repo.create", new=create),
            patch("app.services.skill_proposal.record_audit", new=audit),
        ):
            recorded = await SkillProposalService(_db()).record(
                ctx, changes, agent_id=uuid.uuid4(), conversation_id=None
            )
        assert len(recorded) == 1
        assert create.call_args.kwargs["skill_id"] == own.id
        refused = [
            c for c in audit.call_args_list if c.kwargs["action"] == "skill.change_refused_managed"
        ]
        assert refused[0].kwargs["details"]["managed_issue_url"] == ISSUE


class TestTheLibraryLeavesItAlone:
    def test_a_managed_skill_is_never_refreshed_from_the_library(self):
        ctx = _ctx()
        bundled = LibrarySkill(
            key="belege-abgleich",
            name="belege-abgleich",
            description="x",
            category=None,
            content="# Bundled",
            resources=(),
        )
        plan = _refresh_plan(_managed(ctx), bundled, replace_edited=True)
        assert plan is LibraryRefresh.MANAGED


class TestHowItReads:
    def test_the_read_says_it_is_managed_and_where(self):
        ctx = _ctx()
        read = SkillRead.model_validate(_managed(ctx))
        assert read.managed is True
        assert read.managed_by == SOURCE
        assert read.managed_issue_url == ISSUE
        assert SkillRead.model_validate(_managed(ctx, managed_by=None)).managed is False

    def test_managed_skills_come_first_in_their_own_section(self):
        keys = [
            SkillKey(id=uuid.uuid4(), name="refunds", category=None, visibility="org"),
            SkillKey(
                id=uuid.uuid4(),
                name="belege-abgleich",
                category=None,
                visibility="org",
                managed_by=SOURCE,
            ),
        ]
        sections = by_origin(keys, bundled_names=frozenset(), gallery_industries={})
        assert [(s.key, s.kind) for s in sections] == [
            ("origin:managed", "managed"),
            ("origin:org", "org"),
        ]
        assert sections[0].skill_ids == [keys[1].id]

    def test_a_managed_skill_with_a_bundled_name_is_still_managed(self):
        key = SkillKey(
            id=uuid.uuid4(), name="planning", category=None, visibility="org", managed_by=SOURCE
        )
        sections = by_origin([key], bundled_names=frozenset({"planning"}), gallery_industries={})
        assert [s.kind for s in sections] == ["managed"]


class TestEdges:
    async def test_a_refusal_without_an_issue_link_names_the_source_alone(self, writers):
        ctx = _ctx()
        skill = _managed(ctx)
        skill.managed_issue_url = None
        with _as_user("owner@example.com"), pytest.raises(SkillManagedError) as refused:
            await ensure_skill_writable(_db(), ctx, skill)
        assert refused.value.message == (
            f"This skill is managed in {SOURCE} and cannot be changed here."
        )

    async def test_seeding_leaves_a_managed_skill_alone_without_checking_edit_rights(self):
        ctx = _ctx()
        bundled = LibrarySkill(
            key="belege-abgleich",
            name="belege-abgleich",
            description="x",
            category=None,
            content="# Bundled",
            resources=(),
        )
        get = AsyncMock()
        with patch.object(SkillService, "get", new=get):
            plan = await SkillService(_db())._refresh_bundled(
                ctx, bundled, _managed(ctx), replace_edited=True, wait_for_check=False
            )
        assert plan is LibraryRefresh.MANAGED
        get.assert_not_awaited()

    async def test_skill_for_answers_404_for_a_missing_skill(self):
        with (
            patch("app.services.skill_versions.skill_repo.get", new=AsyncMock(return_value=None)),
            pytest.raises(NotFoundError),
        ):
            await SkillVersionService(_db()).skill_for(_ctx(), uuid.uuid4(), Perm.SKILLS_EDIT)

    async def test_skill_for_reads_a_managed_skill(self, writers):
        ctx = _ctx(OrgRoleName.MEMBER)
        skill = _managed(ctx)
        with (
            _as_user("someone@example.com"),
            patch("app.services.skill_versions.skill_repo.get", new=AsyncMock(return_value=skill)),
        ):
            assert (
                await SkillVersionService(_db()).skill_for(ctx, skill.id, Perm.SKILLS_VIEW) is skill
            )

    async def test_skill_for_hides_a_managed_skill_the_caller_cannot_read(self, writers):
        ctx = _ctx(OrgRoleName.MEMBER)
        skill = _managed(ctx)
        skill.visibility = Visibility.PRIVATE.value
        with (
            _as_user("someone@example.com"),
            patch("app.services.skill_versions.skill_repo.get", new=AsyncMock(return_value=skill)),
            patch(
                "app.services.access.resource_grant_repo.get_level",
                new=AsyncMock(return_value=None),
            ),
            pytest.raises(NotFoundError),
        ):
            await SkillVersionService(_db()).skill_for(ctx, skill.id, Perm.SKILLS_EDIT)

    async def test_seeding_still_installs_a_missing_skill(self):
        ctx = _ctx()
        bundled = LibrarySkill(
            key="planning",
            name="planning",
            description="x",
            category=None,
            content="# Bundled",
            resources=(),
        )
        copy = AsyncMock()
        with patch.object(SkillService, "_copy_library_skill", new=copy):
            plan = await SkillService(_db())._refresh_bundled(
                ctx, bundled, None, replace_edited=False, wait_for_check=False
            )
        assert plan is LibraryRefresh.INSTALL
        copy.assert_awaited_once()

    def test_a_listing_card_says_it_is_managed(self):
        from app.schemas.skill import SkillSummary

        card = SkillSummary(
            id=uuid.uuid4(),
            name="belege-abgleich",
            description="x",
            visibility="org",
            file_count=0,
            built_in=False,
            managed_by=SOURCE,
        )
        assert card.managed is True
        assert card.model_dump()["managed"] is True

    def test_an_unmanaged_copy_is_planned_as_before(self):
        ctx = _ctx()
        bundled = LibrarySkill(
            key="belege-abgleich",
            name="belege-abgleich",
            description="Matches bank transactions with their receipts.",
            category=None,
            content="# Belege",
            resources=(),
        )
        plan = _refresh_plan(_managed(ctx, managed_by=None), bundled, replace_edited=False)
        assert plan is not LibraryRefresh.MANAGED
