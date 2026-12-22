"""
Tests for the course import API views
"""


import os
import shutil
import tarfile
import tempfile

from django.urls import reverse
from openedx_catalog import api as catalog_api
from openedx_learning.api import associate_competency_criterion, create_competency_taxonomy
from openedx_learning.models_api import CompetencyCriterion, RuleType
from openedx_tagging.api import add_tag_to_taxonomy
from path import Path as path
from rest_framework import status
from rest_framework.test import APITestCase
from user_tasks.models import UserTaskStatus

from common.djangoapps.student.tests.factories import StaffFactory, UserFactory
from xmodule.contentstore.django import contentstore
from xmodule.modulestore.tests.django_utils import SharedModuleStoreTestCase
from xmodule.modulestore.tests.factories import BlockFactory, CourseFactory
from xmodule.modulestore.xml_exporter import export_course_to_xml


class CourseImportViewTest(SharedModuleStoreTestCase, APITestCase):
    """
    Test importing courses via a RESTful API (POST method only)
    """
    @classmethod
    def setUpClass(cls):
        super().setUpClass()

        cls.course = CourseFactory.create(display_name='test course', run="Testing_course")
        cls.course_key = cls.course.id

        cls.restricted_course = CourseFactory.create(display_name='restricted test course', run="Restricted_course")
        cls.restricted_course_key = cls.restricted_course.id

        cls.password = 'test'
        cls.student = UserFactory(username='dummy', password=cls.password)
        cls.staff = StaffFactory(course_key=cls.course.id, password=cls.password)
        cls.restricted_staff = StaffFactory(course_key=cls.restricted_course.id, password=cls.password)

        cls.content_dir = path(tempfile.mkdtemp())

        # Create tar test files -----------------------------------------------
        # OK course:
        good_dir = tempfile.mkdtemp(dir=cls.content_dir)
        # test course being deeper down than top of tar file
        embedded_dir = os.path.join(good_dir, "grandparent", "parent")
        os.makedirs(os.path.join(embedded_dir, "course"))
        with open(os.path.join(embedded_dir, "course.xml"), "w+") as f:
            f.write('<course url_name="2013_Spring" org="EDx" course="0.00x"/>')

        with open(os.path.join(embedded_dir, "course", "2013_Spring.xml"), "w+") as f:
            f.write('<course></course>')

        cls.good_tar_filename = "good.tar.gz"
        cls.good_tar_fullpath = os.path.join(cls.content_dir, cls.good_tar_filename)
        with tarfile.open(cls.good_tar_fullpath, "w:gz") as gtar:
            gtar.add(good_dir)

    def get_url(self, course_id):
        """
        Helper function to create the url
        """
        return reverse(
            'courses_api:course_import',
            kwargs={
                'course_id': course_id
            }
        )

    def test_anonymous_import_fails(self):
        """
        Test that an anonymous user cannot access the API and an error is received.
        """
        with open(self.good_tar_fullpath, 'rb') as fp:
            resp = self.client.post(self.get_url(self.course_key), {'course_data': fp}, format='multipart')
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)  # noqa: PT009

    def test_student_import_fails(self):
        """
        Test that a student user cannot access the API and an error is received.
        """
        self.client.login(username=self.student.username, password=self.password)
        with open(self.good_tar_fullpath, 'rb') as fp:
            resp = self.client.post(self.get_url(self.course_key), {'course_data': fp}, format='multipart')
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)  # noqa: PT009

    def test_staff_with_access_import_succeeds(self):
        """
        Test that a staff user can access the API and successfully upload a course
        """
        self.client.login(username=self.staff.username, password=self.password)
        with open(self.good_tar_fullpath, 'rb') as fp:
            resp = self.client.post(self.get_url(self.course_key), {'course_data': fp}, format='multipart')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)  # noqa: PT009

    def test_staff_has_no_access_import_fails(self):
        """
        Test that a staff user can't access another course via the API
        """
        self.client.login(username=self.staff.username, password=self.password)
        with open(self.good_tar_fullpath, 'rb') as fp:
            resp = self.client.post(self.get_url(self.restricted_course_key), {'course_data': fp}, format='multipart')
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)  # noqa: PT009

    def test_student_get_status_fails(self):
        """
        Test that a student user cannot access the API and an error is received.
        """
        self.client.login(username=self.student.username, password=self.password)
        resp = self.client.get(self.get_url(self.course_key), {'task_id': '1234', 'filename': self.good_tar_filename})
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)  # noqa: PT009

    def test_anonymous_get_status_fails(self):
        """
        Test that an anonymous user cannot access the API and an error is received.
        """
        resp = self.client.get(self.get_url(self.course_key), {'task_id': '1234', 'filename': self.good_tar_filename})
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)  # noqa: PT009

    def test_staff_get_status_succeeds(self):
        """
        Test that an import followed by a get status results in success

        Note: This relies on the fact that we process imports synchronously during testing
        """
        self.client.login(username=self.staff.username, password=self.password)
        with open(self.good_tar_fullpath, 'rb') as fp:
            resp = self.client.post(self.get_url(self.course_key), {'course_data': fp}, format='multipart')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)  # noqa: PT009
        resp = self.client.get(
            self.get_url(self.course_key),
            {'task_id': resp.data['task_id'], 'filename': self.good_tar_filename},
            format='multipart'
        )
        self.assertEqual(resp.data['state'], UserTaskStatus.SUCCEEDED)  # noqa: PT009

    def test_staff_import_of_a_course_with_competency_criteria_succeeds(self):
        """
        Test that importing a course export with competency criteria through the API succeeds, and adds its rules

        Note: This relies on the fact that we process imports synchronously during testing, so the import runs
        inside the request, which must not be wrapped in a transaction.
        """
        source = CourseFactory.create(org='CriteriaOrg', number='source', run='2026_Run')
        catalog_api.create_course_run_for_modulestore_course_with(source.id, title=source.display_name)
        chapter = BlockFactory.create(parent_location=source.location, category='chapter')
        sequential = BlockFactory.create(parent_location=chapter.location, category='sequential')
        tag = add_tag_to_taxonomy(create_competency_taxonomy(name='Competencies'), 'Critical Thinking')
        rule_payload = {'op': 'gte', 'value': 0.75, 'scale': 'percent'}
        associate_competency_criterion(
            tag.id,
            str(sequential.location),
            rule_type_override=RuleType.GRADE,
            rule_payload_override=rule_payload,
        )
        export_root = path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, export_root, ignore_errors=True)
        export_course_to_xml(self.store, contentstore(), source.id, export_root, 'exported')
        tar_filename = 'competency_criteria.tar.gz'
        tar_fullpath = os.path.join(export_root, tar_filename)
        with tarfile.open(tar_fullpath, 'w:gz') as tar:
            tar.add(os.path.join(export_root, 'exported'), arcname='exported')

        destination = CourseFactory.create(org='CriteriaOrg', number='destination', run='2026_Run')
        destination_run = catalog_api.create_course_run_for_modulestore_course_with(
            destination.id, title=destination.display_name,
        )
        destination_staff = StaffFactory(course_key=destination.id, password=self.password)

        self.client.login(username=destination_staff.username, password=self.password)
        with open(tar_fullpath, 'rb') as fp:
            resp = self.client.post(self.get_url(destination.id), {'course_data': fp}, format='multipart')
        assert resp.status_code == status.HTTP_200_OK
        status_resp = self.client.get(
            self.get_url(destination.id),
            {'task_id': resp.data['task_id'], 'filename': tar_filename},
            format='multipart'
        )

        assert status_resp.data['state'] == UserTaskStatus.SUCCEEDED, status_resp.data
        rules = CompetencyCriterion.objects.filter(group__parent__course=destination_run)
        assert [(c.object_tag.object_id, c.rule_type_override, c.rule_payload_override) for c in rules] == [
            (str(destination.id.make_usage_key('sequential', sequential.location.block_id)), 'Grade', rule_payload),
        ]

    def test_staff_no_access_get_status_fails(self):
        """
        Test that an import followed by a get status as an unauthorized staff fails

        Note: This relies on the fact that we process imports synchronously during testing
        """
        self.client.login(username=self.staff.username, password=self.password)
        with open(self.good_tar_fullpath, 'rb') as fp:
            resp = self.client.post(self.get_url(self.course_key), {'course_data': fp}, format='multipart')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)  # noqa: PT009

        task_id = resp.data['task_id']
        resp = self.client.get(
            self.get_url(self.course_key),
            {'task_id': task_id, 'filename': self.good_tar_filename},
            format='multipart'
        )
        self.assertEqual(resp.data['state'], UserTaskStatus.SUCCEEDED)  # noqa: PT009

        self.client.logout()

        self.client.login(username=self.restricted_staff.username, password=self.password)
        resp = self.client.get(
            self.get_url(self.course_key),
            {'task_id': task_id, 'filename': self.good_tar_filename},
            format='multipart'
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)  # noqa: PT009

    def test_course_task_mismatch_get_status_fails(self):
        """
        Test that an import followed by a get status as an unauthorized staff fails

        Note: This relies on the fact that we process imports synchronously during testing
        """
        self.client.login(username=self.staff.username, password=self.password)
        with open(self.good_tar_fullpath, 'rb') as fp:
            resp = self.client.post(self.get_url(self.course_key), {'course_data': fp}, format='multipart')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)  # noqa: PT009

        task_id = resp.data['task_id']
        resp = self.client.get(
            self.get_url(self.restricted_course_key),
            {'task_id': task_id, 'filename': self.good_tar_filename},
            format='multipart'
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)  # noqa: PT009
