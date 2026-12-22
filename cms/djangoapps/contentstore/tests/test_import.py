# pylint: disable=protected-access
"""
Tests for import_course_from_xml using the mongo modulestore.
"""


import copy
import shutil
import tempfile
from unittest import skip
from unittest.mock import patch
from uuid import uuid4

import ddt
import pytest
from django.conf import settings
from django.core.files.storage import storages
from django.db.models import Q
from django.test.client import Client
from django.test.utils import override_settings
from openedx_catalog import api as catalog_api
from openedx_learning.api import (
    COMPETENCY_CRITERIA_FILE_NAME,
    associate_competency_criterion,
    create_competency_taxonomy,
)
from openedx_learning.models_api import CompetencyCriteriaGroup, CompetencyCriterion, RuleType
from openedx_tagging.api import add_tag_to_taxonomy
from openedx_tagging.models import ObjectTag
from path import Path as path
from storages.backends.s3boto3 import S3Boto3Storage

from common.djangoapps.util.storage import resolve_storage_backend
from xmodule.contentstore.django import contentstore
from xmodule.exceptions import NotFoundError
from xmodule.modulestore import ModuleStoreEnum
from xmodule.modulestore.django import modulestore
from xmodule.modulestore.tests.django_utils import ModuleStoreTestCase
from xmodule.modulestore.tests.factories import BlockFactory, CourseFactory
from xmodule.modulestore.xml_exporter import export_course_to_xml
from xmodule.modulestore.xml_importer import CourseImportManager, import_course_from_xml

TEST_DATA_CONTENTSTORE = copy.deepcopy(settings.CONTENTSTORE)
TEST_DATA_CONTENTSTORE['DOC_STORE_CONFIG']['db'] = 'test_xcontent_%s' % uuid4().hex  # noqa: UP031

TEST_DATA_DIR = settings.COMMON_TEST_DATA_ROOT


@ddt.ddt
@override_settings(CONTENTSTORE=TEST_DATA_CONTENTSTORE, SEARCH_ENGINE=None)
class ContentStoreImportTest(ModuleStoreTestCase):
    """
    Tests that rely on the toy and test_import_course courses.
    NOTE: refactor using CourseFactory so they do not.
    """
    def setUp(self):
        super().setUp()

        self.client = Client()
        self.client.login(username=self.user.username, password=self.user_password)

        # block_structure.update_course_in_cache cannot succeed in tests, as it needs to be run async on an lms worker
        self.task_patcher = patch('openedx.core.djangoapps.content.block_structure.tasks.update_course_in_cache_v2')
        self._mock_lms_task = self.task_patcher.start()

    def tearDown(self):
        self.task_patcher.stop()
        super().tearDown()

    def load_test_import_course(self, target_id=None, create_if_not_present=True, module_store=None):
        '''
        Load the standard course used to test imports
        (for do_import_static=False behavior).
        '''
        content_store = contentstore()
        if module_store is None:
            module_store = modulestore()
        import_course_from_xml(
            module_store,
            self.user.id,
            TEST_DATA_DIR,
            ['test_import_course'],
            static_content_store=content_store,
            do_import_static=False,
            verbose=True,
            target_id=target_id,
            create_if_not_present=create_if_not_present,
        )
        course_id = module_store.make_course_key('edX', 'test_import_course', '2012_Fall')
        course = module_store.get_course(course_id)
        self.assertIsNotNone(course)  # noqa: PT009

        return module_store, content_store, course

    def test_import_course_into_similar_namespace(self):
        # Checks to make sure that a course with an org/course like
        # edx/course can be imported into a namespace with an org/course
        # like edx/course_name
        module_store, __, course = self.load_test_import_course()
        course_items = import_course_from_xml(
            module_store,
            self.user.id,
            TEST_DATA_DIR,
            ['test_import_course_2'],
            target_id=course.id,
            verbose=True,
        )
        self.assertEqual(len(course_items), 1)  # noqa: PT009

    def test_unicode_chars_in_course_name_import(self):
        """
        # Test that importing course with unicode 'id' and 'display name' doesn't give UnicodeEncodeError
        """
        # Test with the split modulestore because store.has_course fails in old mongo with unicode characters.
        with modulestore().default_store(ModuleStoreEnum.Type.split):
            module_store = modulestore()
            course_id = module_store.make_course_key('Юникода', 'unicode_course', 'échantillon')
            import_course_from_xml(
                module_store,
                self.user.id,
                TEST_DATA_DIR,
                ['2014_Uni'],
                target_id=course_id,
                create_if_not_present=True
            )

            course = module_store.get_course(course_id)
            self.assertIsNotNone(course)  # noqa: PT009

            # test that course 'display_name' same as imported course 'display_name'
            self.assertEqual(course.display_name, "Φυσικά το όνομα Unicode")  # noqa: PT009

    def test_static_import(self):
        '''
        Stuff in static_import should always be imported into contentstore
        '''
        _, content_store, course = self.load_test_import_course()

        # make sure we have ONE asset in our contentstore ("should_be_imported.html")
        all_assets, count = content_store.get_all_content_for_course(course.id)
        print("len(all_assets)=%d" % len(all_assets))  # noqa: UP031
        self.assertEqual(len(all_assets), 1)  # noqa: PT009
        self.assertEqual(count, 1)  # noqa: PT009

        content = None
        try:
            location = course.id.make_asset_key('asset', 'should_be_imported.html')
            content = content_store.find(location)
        except NotFoundError:
            pass

        self.assertIsNotNone(content)  # noqa: PT009

        # make sure course.static_asset_path is correct
        print(f"static_asset_path = {course.static_asset_path}")
        self.assertEqual(course.static_asset_path, 'test_import_course')  # noqa: PT009

    def test_asset_import_nostatic(self):
        '''
        This test validates that an image asset is NOT imported when do_import_static=False
        '''
        content_store = contentstore()

        module_store = modulestore()
        import_course_from_xml(
            module_store, self.user.id, TEST_DATA_DIR, ['toy'],
            static_content_store=content_store, do_import_static=False,
            do_import_python_lib=False,  # python_lib.zip is special-cased -- exclude it too
            create_if_not_present=True, verbose=True
        )

        course = module_store.get_course(module_store.make_course_key('edX', 'toy', '2012_Fall'))

        # make sure we have NO assets in our contentstore
        all_assets, count = content_store.get_all_content_for_course(course.id)
        self.assertEqual(all_assets, [])  # noqa: PT009
        self.assertEqual(count, 0)  # noqa: PT009

    def test_no_static_link_rewrites_on_import(self):
        module_store = modulestore()
        courses = import_course_from_xml(
            module_store, self.user.id, TEST_DATA_DIR, ['toy'], do_import_static=False, verbose=True,
            create_if_not_present=True
        )
        course_key = courses[0].id

        handouts = module_store.get_item(course_key.make_usage_key('course_info', 'handouts'))
        self.assertIn('/static/', handouts.data)  # noqa: PT009

        handouts = module_store.get_item(course_key.make_usage_key('html', 'toyhtml'))
        self.assertIn('/static/', handouts.data)  # noqa: PT009

    def test_tab_name_imports_correctly(self):
        _module_store, _content_store, course = self.load_test_import_course()
        print(f"course tabs = {course.tabs}")
        self.assertEqual(course.tabs[1]['name'], 'Syllabus')  # noqa: PT009

    def test_reimport(self):
        __, __, course = self.load_test_import_course(create_if_not_present=True)
        self.load_test_import_course(target_id=course.id)

    @skip("OldMongo Deprecation")
    def test_rewrite_reference_list(self):
        # This test fails with split modulestore (the HTML component is not in "different_course_id" namespace).
        # More investigation needs to be done.
        module_store = modulestore()
        target_id = module_store.make_course_key('testX', 'conditional_copy', 'copy_run')
        import_course_from_xml(
            module_store,
            self.user.id,
            TEST_DATA_DIR,
            ['conditional'],
            target_id=target_id,
            create_if_not_present=True
        )
        conditional_block = module_store.get_item(
            target_id.make_usage_key('conditional', 'condone')
        )
        self.assertIsNotNone(conditional_block)  # noqa: PT009
        different_course_id = module_store.make_course_key('edX', 'different_course', 'course_run')
        self.assertListEqual(  # noqa: PT009
            [
                target_id.make_usage_key('problem', 'choiceprob'),
                different_course_id.make_usage_key('html', 'for_testing_import_rewrites')
            ],
            conditional_block.sources_list
        )
        self.assertListEqual(  # noqa: PT009
            [
                target_id.make_usage_key('html', 'congrats'),
                target_id.make_usage_key('html', 'secret_page')
            ],
            conditional_block.show_tag_list
        )

    def test_rewrite_reference_value_dict_published(self):
        """
        Test rewriting references in ReferenceValueDict, specifically with published content.
        """
        self._verify_split_test_import(
            'split_test_copy',
            'split_test_block',
            'split1',
            {"0": 'sample_0', "2": 'sample_2'},
        )

    def test_rewrite_reference_value_dict_draft(self):
        """
        Test rewriting references in ReferenceValueDict, specifically with draft content.
        """
        self._verify_split_test_import(
            'split_test_copy_with_draft',
            'split_test_block_draft',
            'fb34c21fe64941999eaead421a8711b8',
            {"0": '9f0941d021414798836ef140fb5f6841', "1": '0faf29473cf1497baa33fcc828b179cd'},
        )

    def _verify_split_test_import(self, target_course_name, source_course_name, split_test_name, groups_to_verticals):  # pylint: disable=missing-function-docstring
        module_store = modulestore()
        target_id = module_store.make_course_key('testX', target_course_name, 'copy_run')
        import_course_from_xml(
            module_store,
            self.user.id,
            TEST_DATA_DIR,
            [source_course_name],
            target_id=target_id,
            create_if_not_present=True
        )
        split_test_block = module_store.get_item(
            target_id.make_usage_key('split_test', split_test_name)
        )
        self.assertIsNotNone(split_test_block)  # noqa: PT009

        remapped_verticals = {
            key: target_id.make_usage_key('vertical', value) for key, value in groups_to_verticals.items()
        }

        self.assertEqual(remapped_verticals, split_test_block.group_id_to_child)  # noqa: PT009

    def test_video_components_present_while_import(self):
        """
        Test that video components with same edx_video_id are present while re-importing
        """
        module_store = modulestore()
        course_id = module_store.make_course_key('edX', 'test_import_course', '2012_Fall')

        # Import first time
        __, __, course = self.load_test_import_course(target_id=course_id, module_store=module_store)

        # Re-import
        __, __, re_course = self.load_test_import_course(target_id=course.id, module_store=module_store)

        vertical = module_store.get_item(re_course.id.make_usage_key('vertical', 'vertical_test'))

        video = module_store.get_item(vertical.children[1])
        self.assertEqual(video.display_name, 'default')  # noqa: PT009

    @override_settings(
        COURSE_IMPORT_EXPORT_STORAGE="cms.djangoapps.contentstore.storage.ImportExportS3Storage",
        STORAGES={
            'default': {
                'BACKEND': "django.core.files.storage.FileSystemStorage"
            }
        }
    )
    def test_default_storage(self):
        """ Ensure the default storage is invoked, even if course export storage is configured """
        storage = storages["default"]
        self.assertEqual(storage.__class__.__name__, "FileSystemStorage")  # noqa: PT009

    @override_settings(
        COURSE_IMPORT_EXPORT_STORAGE="cms.djangoapps.contentstore.storage.ImportExportS3Storage",
        STORAGES={
            'default': {
                'BACKEND': "django.core.files.storage.FileSystemStorage"
            }
        },
        COURSE_IMPORT_EXPORT_BUCKET="bucket_name_test"
    )
    def test_resolve_happy_path_storage(self):
        """ Make sure that the correct course export storage is being used """
        storage = resolve_storage_backend(
            storage_key="course_import_export",
            legacy_setting_key="COURSE_IMPORT_EXPORT_STORAGE"
        )
        self.assertEqual(storage.__class__.__name__, "ImportExportS3Storage")  # noqa: PT009
        self.assertEqual(storage.bucket_name, "bucket_name_test")  # noqa: PT009

    @override_settings()
    def test_resolve_storage_with_no_config(self):
        """ If no storage setup is defined, we get FileSystemStorage by default """
        del settings.COURSE_IMPORT_EXPORT_STORAGE
        del settings.COURSE_IMPORT_EXPORT_BUCKET
        storage = resolve_storage_backend(
            storage_key="course_import_export",
            legacy_setting_key="COURSE_IMPORT_EXPORT_STORAGE"
        )
        self.assertEqual(storage.__class__.__name__, "FileSystemStorage")  # noqa: PT009

    @override_settings(
        COURSE_IMPORT_EXPORT_STORAGE=None,
        COURSE_IMPORT_EXPORT_BUCKET="bucket_name_test",
        STORAGES={
            'course_import_export': {
                'BACKEND': 'cms.djangoapps.contentstore.storage.ImportExportS3Storage',
                'OPTIONS': {}
            }
        }
    )
    def test_resolve_storage_using_django5_settings(self):
        """ Simulating a Django 4 environment using Django 5 Storages configuration """
        storage = resolve_storage_backend(
            storage_key="course_import_export",
            legacy_setting_key="COURSE_IMPORT_EXPORT_STORAGE"
        )
        self.assertEqual(storage.__class__.__name__, "ImportExportS3Storage")  # noqa: PT009
        self.assertEqual(storage.bucket_name, "bucket_name_test")  # noqa: PT009

    @override_settings(
        STORAGES={
            'course_import_export': {
                'BACKEND': 'storages.backends.s3boto3.S3Boto3Storage',
                'OPTIONS': {
                    'bucket_name': 'bucket_name_test'
                }
            }
        }
    )
    def test_resolve_storage_using_django5_settings_with_options(self):
        """ Ensure we call the storage class with the correct parameters and Django 5 setup """
        del settings.COURSE_IMPORT_EXPORT_STORAGE
        del settings.COURSE_IMPORT_EXPORT_BUCKET
        storage = resolve_storage_backend(
            storage_key="course_import_export",
            legacy_setting_key="COURSE_IMPORT_EXPORT_STORAGE"
        )
        self.assertEqual(storage.__class__.__name__, S3Boto3Storage.__name__)  # noqa: PT009
        self.assertEqual(storage.bucket_name, "bucket_name_test")  # noqa: PT009


@override_settings(CONTENTSTORE=TEST_DATA_CONTENTSTORE, SEARCH_ENGINE=None)
@patch('xmodule.modulestore.xml_importer.import_competency_criteria_for_course')
class CompetencyCriteriaImportHookTest(ModuleStoreTestCase):
    """
    Tests that the course import passes the export's competency criteria file to openedx-core.
    """

    def _import_course_with_criteria_file(self, target_id, contents):
        """
        Import a copy of test_import_course that has `contents` as its competency criteria file, or none if None.
        """
        data_root = path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, data_root, ignore_errors=True)
        shutil.copytree(path(TEST_DATA_DIR) / 'test_import_course', data_root / 'test_import_course')
        if contents is not None:
            (data_root / 'test_import_course' / COMPETENCY_CRITERIA_FILE_NAME).write_bytes(contents)
        import_course_from_xml(
            self.store,
            self.user.id,
            data_root,
            ['test_import_course'],
            target_id=target_id,
            create_if_not_present=True,
            do_import_static=False,
        )

    def test_criteria_file_is_passed_with_the_destination_key(self, mock_import):
        target_id = self.store.make_course_key('edX', 'criteria_destination', '2026_Run')  # not the source's key
        contents = b'{"version": 1, "competencies": []}'
        self._import_course_with_criteria_file(target_id, contents)
        mock_import.assert_called_once_with(target_id, contents)

    def test_no_criteria_file_means_no_call(self, mock_import):
        target_id = self.store.make_course_key('edX', 'criteria_destination', '2026_Run')
        self._import_course_with_criteria_file(target_id, None)
        mock_import.assert_not_called()

    def test_an_error_from_the_criteria_import_fails_the_course_import(self, mock_import):
        # ValueError, because the tags import's try/except in run_imports would log and swallow it.
        # post_course_import isn't called, which also shows the criteria import runs before it.
        mock_import.side_effect = ValueError('boom')
        target_id = self.store.make_course_key('edX', 'criteria_destination', '2026_Run')
        with patch.object(CourseImportManager, 'post_course_import') as mock_post_course_import:
            with pytest.raises(ValueError, match='boom'):
                self._import_course_with_criteria_file(target_id, b'{"version": 1, "competencies": []}')
        mock_post_course_import.assert_not_called()


@override_settings(CONTENTSTORE=TEST_DATA_CONTENTSTORE, SEARCH_ENGINE=None)
class CompetencyCriteriaImportTest(ModuleStoreTestCase):
    """
    Tests that a course export's competency criteria come back through the real course import, without mocking
    the criteria import.
    """
    RULE_PAYLOAD = {'op': 'gte', 'value': 0.75, 'scale': 'percent'}

    def setUp(self):
        super().setUp()
        self.export_root = self._export_source_course()

    def _create_course_with_run(self, course):
        """
        Create the CourseRun row that signals would create, as they are disabled in ModuleStoreTestCase.
        """
        return catalog_api.create_course_run_for_modulestore_course_with(course.id, title=course.display_name)

    def _export_source_course(self):
        """
        Create a source course with two rules on its two sequentials, export it, and return the export's root.

        Sets `self.source`, `self.source_run`, `self.tag` and `self.sequentials`.
        """
        self.source = CourseFactory.create(org='CriteriaOrg', number='source', run='2026_Run')
        self.source_run = self._create_course_with_run(self.source)
        chapter = BlockFactory.create(parent_location=self.source.location, category='chapter')
        self.sequentials = [
            BlockFactory.create(parent_location=chapter.location, category='sequential') for _ in range(2)
        ]
        taxonomy = create_competency_taxonomy(name='Competencies')
        self.tag = add_tag_to_taxonomy(taxonomy, 'Critical Thinking')
        first = associate_competency_criterion(
            self.tag.id,
            str(self.sequentials[0].location),
            rule_type_override=RuleType.GRADE,
            rule_payload_override=self.RULE_PAYLOAD,
        )
        associate_competency_criterion(
            self.tag.id,
            str(self.sequentials[1].location),
            group_id=first.group_id,
            rule_type_override=RuleType.GRADE,
            rule_payload_override=self.RULE_PAYLOAD,
        )
        export_root = path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, export_root, ignore_errors=True)
        export_course_to_xml(self.store, contentstore(), self.source.id, export_root, 'exported')
        return export_root

    def _import_export(self, export_root, target_id):
        """
        Import the export into the course `target_id`, and return the messages the criteria import logged.
        """
        with self.assertLogs('openedx_learning.applets.cbe.api', 'INFO') as logs:
            import_course_from_xml(
                self.store,
                self.user.id,
                export_root,
                ['exported'],
                target_id=target_id,
                create_if_not_present=True,
                do_import_static=False,
            )
        return [record.getMessage() for record in logs.records]

    def test_import_into_a_new_course_run_adds_its_rules(self):
        # An empty course with its own CourseRun, the state Studio leaves after "New course".
        destination = CourseFactory.create(org='CriteriaOrg', number='destination', run='2026_Run')
        destination_run = self._create_course_with_run(destination)

        def source_snapshot():
            return (
                list(CompetencyCriterion.objects.filter(group__parent__course=self.source_run).order_by('pk').values()),
                list(
                    CompetencyCriteriaGroup.objects.filter(
                        Q(course=self.source_run) | Q(parent__course=self.source_run)
                    ).order_by('pk').values()
                ),
                list(
                    ObjectTag.objects.filter(object_id__in=[str(s.location) for s in self.sequentials])
                    .order_by('pk')
                    .values_list('id', 'archived')
                ),
            )

        before = source_snapshot()
        assert len(before[0]) == 2

        messages = self._import_export(self.export_root, destination.id)

        rules = CompetencyCriterion.objects.filter(group__parent__course=destination_run).order_by(
            'object_tag__object_id'
        )
        assert [(c.object_tag.object_id, c.rule_type_override, c.rule_payload_override) for c in rules] == sorted(
            (
                str(destination.id.make_usage_key('sequential', sequential.location.block_id)),
                'Grade',
                self.RULE_PAYLOAD,
            )
            for sequential in self.sequentials
        )
        assert len({c.group_id for c in rules}) == 1
        assert source_snapshot() == before
        assert messages == [
            f'Imported competency criteria into {destination.id}: created 1 groups below the course level and 2 rules, '
            'skipped 0 competencies.',
        ]

    def test_reimporting_its_own_export_keeps_the_rules(self):
        sequential_ids = [str(sequential.location) for sequential in self.sequentials]

        def snapshot():
            return (
                list(CompetencyCriterion.objects.order_by('pk').values()),
                list(CompetencyCriteriaGroup.objects.order_by('pk').values()),
                list(
                    ObjectTag.objects.filter(object_id__in=sequential_ids).order_by('pk').values_list('id', 'archived')
                ),
            )

        before = snapshot()
        assert len(before[0]) == 2
        messages = self._import_export(self.export_root, self.source.id)

        assert snapshot() == before
        assert messages == [
            f'Competency {self.tag.external_id!r} has no rule to import into {self.source.id}.',
            f'Imported competency criteria into {self.source.id}: created 0 groups below the course level and 0 rules, '
            'skipped 0 competencies.',
        ]
