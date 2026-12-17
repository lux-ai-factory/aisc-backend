"""
Correction publishes as an append-only revision of the latest AI card.

The footer save-choice `change=correction` appends a new `SystemVersion` row
with the same `number`, `revision + 1` and `amends` pointing at the prior
revision; a normal save still cuts the next number. Only the latest revision of
the latest number may be corrected, and the one audit writer records `correct`.
"""
import unittest.mock as mock
import uuid

from django.test import TestCase
from ninja.testing import TestAsyncClient

from aisc_backend.models.project import Project
from aisc_backend.models.project_member import MembershipRole, ProjectMember
from aisc_backend.models.system import PublishedSnapshotError, SystemVersion
from aisc_qualification.models import Qualification
from aisc_qualification.routers import qualification as qualification_module
from aisc_qualification.routers.qualification import router as qualification_router
from aisc_qualification.services import publication

client = TestAsyncClient(qualification_router)


async def _project(name="revisions-project", role=MembershipRole.Owner):
    project = await Project.objects.acreate(name=name, description="", status="Ready")
    await ProjectMember.objects.acreate(project=project, subject="development", role=role)
    return project


async def _save_draft(project, answers=None):
    resp = await client.post(
        f"/{project.pid}/qualification",
        json={"questionnaire_id": "", "answers": answers or {"q1": "yes"}},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _complete(project, qualification_pid, change=None):
    query = f"?change={change}" if change is not None else ""
    with mock.patch(
        "aisc_qualification.services.qualification_service.build_card",
        new=mock.AsyncMock(return_value={"format": "airo-min"}),
    ):
        return await client.post(
            f"/{project.pid}/qualification/{qualification_pid}/complete{query}"
        )


class PublicationRevisionsTest(TestCase):

    async def test_correction_appends_revision_under_the_same_number(self):
        project = await _project()
        first = (await _complete(project, (await _save_draft(project))["pid"])).json()
        self.assertEqual(first["system_version"]["number"], 1)
        self.assertEqual(first["system_version"]["revision"], 1)
        first_version_pid = first["system_version"]["pid"]

        correction_draft = await _save_draft(project, {"q1": "corrected"})
        with mock.patch.object(qualification_module, "log_action") as log:
            corrected = await _complete(
                project, correction_draft["pid"], change="correction"
            )
        self.assertEqual(corrected.status_code, 200, corrected.text)
        body = corrected.json()
        self.assertEqual(body["status"], "completed")
        self.assertEqual(body["system_version"]["number"], 1)
        self.assertEqual(body["system_version"]["revision"], 2)
        self.assertNotEqual(body["system_version"]["pid"], first_version_pid)

        old_version = await SystemVersion.objects.aget(pid=first_version_pid)
        new_version = await SystemVersion.objects.aget(pid=body["system_version"]["pid"])
        self.assertEqual(old_version.revision, 1)
        self.assertEqual(new_version.revision, 2)
        self.assertEqual(new_version.amends_id, old_version.pk)
        # The old revision stays readable by its own pid and by number+revision.
        old_detail = (await client.get(
            f"/{project.pid}/qualification/{first['pid']}"
        )).json()
        self.assertEqual(old_detail["system_version"]["revision"], 1)
        old_by_revision = await client.get(
            f"/{project.pid}/system-versions/1?revision=1"
        )
        self.assertEqual(old_by_revision.status_code, 200, old_by_revision.text)
        self.assertEqual(old_by_revision.json()["pid"], first_version_pid)

        # Default readers resolve the latest revision for that number.
        latest = (await client.get(f"/{project.pid}/system-versions/latest")).json()
        self.assertEqual((latest["number"], latest["revision"]), (1, 2))
        by_number = (await client.get(f"/{project.pid}/system-versions/1")).json()
        self.assertEqual(by_number["pid"], body["system_version"]["pid"])
        listed = (await client.get(f"/{project.pid}/system-versions")).json()
        self.assertEqual([(v["number"], v["revision"]) for v in listed], [(1, 2)])
        all_rows = (await client.get(
            f"/{project.pid}/system-versions?include_revisions=true"
        )).json()
        self.assertEqual(
            [(v["number"], v["revision"]) for v in all_rows], [(1, 2), (1, 1)]
        )

        # The one audit writer records the correction under `correct`.
        log.assert_called_once()
        _, kwargs = log.call_args
        self.assertEqual(kwargs["action"], "correct")
        self.assertEqual(kwargs["resource_type"], "qualification")
        self.assertEqual(kwargs["metadata"]["systemVersion"], 1)
        self.assertEqual(kwargs["metadata"]["revision"], 2)

    async def test_a_normal_save_after_a_correction_cuts_the_next_number(self):
        project = await _project("revisions-next")
        v1 = (await _complete(project, (await _save_draft(project))["pid"])).json()
        corrected = (await _complete(
            project, (await _save_draft(project))["pid"], change="correction"
        )).json()
        self.assertEqual(corrected["system_version"]["number"], 1)
        self.assertEqual(corrected["system_version"]["revision"], 2)

        next_version = (await _complete(
            project, (await _save_draft(project))["pid"], change="system"
        )).json()
        self.assertEqual(next_version["system_version"]["number"], 2)
        self.assertEqual(next_version["system_version"]["revision"], 1)
        latest = (await client.get(f"/{project.pid}/system-versions/latest")).json()
        self.assertEqual((latest["number"], latest["revision"]), (2, 1))
        # The old revision is still there under its number.
        one = await SystemVersion.objects.aget(number=1, revision=1)
        self.assertEqual(one.pid, uuid.UUID(v1["system_version"]["pid"]))

    async def test_correction_without_a_published_version_is_refused(self):
        project = await _project("revisions-empty")
        resp = await _complete(
            project, (await _save_draft(project))["pid"], change="correction"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("no published version", resp.json()["detail"])
        self.assertEqual(await SystemVersion.objects.acount(), 0)

    async def test_only_the_latest_revision_of_the_latest_number_is_correctable(self):
        project = await _project("revisions-stale")
        first = (await _complete(project, (await _save_draft(project))["pid"])).json()
        await _complete(project, (await _save_draft(project))["pid"], change="correction")
        old_qualification = await Qualification.objects.aget(pid=first["pid"])
        with self.assertRaises(publication.CorrectionUnavailable):
            await publication.publish(
                project,
                old_qualification,
                card={"format": "airo-min"},
                successor=True,
                correction=True,
            )

    async def test_a_viewer_cannot_complete_a_correction(self):
        project = await _project("revisions-viewer", role=MembershipRole.Viewer)
        draft_resp = await client.post(
            f"/{project.pid}/qualification",
            json={"questionnaire_id": "", "answers": {"q1": "yes"}},
        )
        # saving a draft already needs an editor
        self.assertEqual(draft_resp.status_code, 403)
        resp = await client.post(
            f"/{project.pid}/qualification/00000000-0000-0000-0000-000000000000/complete"
            "?change=correction",
        )
        self.assertEqual(resp.status_code, 403)

    async def test_an_unknown_change_is_refused(self):
        project = await _project("revisions-bad-change")
        draft = await _save_draft(project)
        resp = await _complete(project, draft["pid"], change="amend")
        self.assertEqual(resp.status_code, 422)
        self.assertEqual(await SystemVersion.objects.acount(), 0)

    async def test_a_version_row_is_append_only(self):
        project = await _project("revisions-append-only")
        draft = await _save_draft(project)
        completed = (await _complete(project, draft["pid"])).json()
        row = await SystemVersion.objects.aget(pid=completed["system_version"]["pid"])
        self.assertEqual(row.revision, 1)
        self.assertIsNone(row.amends_id)
        row.name = "changed"
        with self.assertRaises(PublishedSnapshotError):
            await row.asave()
        with self.assertRaises(PublishedSnapshotError):
            await row.adelete()
