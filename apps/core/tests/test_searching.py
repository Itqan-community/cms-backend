from apps.content.models import Asset, AssetVersion
from apps.core.ninja_utils.searching import Searching, translated_field_paths
from apps.core.tests.base import BaseTestCase


class TranslatedFieldPathsTest(BaseTestCase):
    def test_translated_field_paths_where_field_is_translated_should_return_one_path_per_language(self):
        self.assertEqual(["name_en", "name_ar"], translated_field_paths(Asset, "name"))

    def test_translated_field_paths_where_path_crosses_relations_should_keep_the_relations(self):
        self.assertEqual(["publisher__name_en", "publisher__name_ar"], translated_field_paths(Asset, "publisher__name"))
        self.assertEqual(["tags__name_en", "tags__name_ar"], translated_field_paths(Asset, "tags__name"))
        self.assertEqual(["asset__name_en", "asset__name_ar"], translated_field_paths(AssetVersion, "asset__name"))

    def test_translated_field_paths_where_field_is_not_translated_should_return_path_unchanged(self):
        for path in ["category", "tags__slug", "name_ar", "publisher__name_en", "no_such__field"]:
            with self.subTest(path=path):
                self.assertEqual([path], translated_field_paths(Asset, path))


class SearchingConditionsTest(BaseTestCase):
    def test_construct_search_where_field_has_lookup_prefix_should_keep_it_for_each_language(self):
        self.assertEqual(
            ["name_en__istartswith", "name_ar__istartswith"],
            Searching(search_fields=["^name"]).construct_search("^name", Asset),
        )

    def test_searching_queryset_where_items_are_a_list_should_match_the_attribute_as_given(self):
        searcher = Searching(search_fields=["name"])
        items = [{"name": "Hafs"}, {"name": "Warsh"}]

        result = searcher.searching_queryset(items, searcher.Input(search="haf"))

        self.assertEqual([{"name": "Hafs"}], result)
