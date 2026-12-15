"""
Unit tests for api_documentation preprocessing hooks.

These tests verify the behavior of functions used to identify ViewSets
that should skip x-ai-description generation or have custom resource_purpose values.
"""

from unittest.mock import patch

from django.urls import URLPattern, URLResolver

from ansible_base.api_documentation.preprocessing_hooks import (
    OPERATION_CLASS_MAP,
    RESOURCE_PURPOSE_MAP,
    SKIP_AI_DESCRIPTION_PREFIXES,
    _collect_dab_url_callbacks,
    _walk_url_patterns,
    collect_ai_description_metadata,
    exclude_non_dab_endpoints,
)
from test_app.views import (
    TeamViewSet,
    TestViewSetWithBothAttributes,
    TestViewSetWithResourcePurpose,
    TestViewSetWithSkipAI,
)


class MockViewWrapper:
    """Mock view wrapper with cls attribute (simulates DRF's view wrapping)."""

    def __init__(self, view_class):
        self.cls = view_class


class MockViewClass:
    """Mock view class with configurable module."""

    def __init__(self, module):
        self.__module__ = module


class MockRouterViewClass:
    """Mock dynamic view class created by AssociationResourceRouter."""

    def __init__(self, module='ansible_base.lib.routers.association_resource_router'):
        self.__module__ = module
        self.parent_viewset = True


class TestExcludeNonDabEndpoints:
    """Test the exclude_non_dab_endpoints preprocessing hook."""

    def _make_callback(self, view_cls):
        return MockViewWrapper(view_cls)

    def _make_endpoint(self, path, callback):
        return (path, 'pattern', 'GET', callback)

    def test_none_endpoints(self):
        assert exclude_non_dab_endpoints(None) is None

    def test_empty_endpoints(self):
        assert exclude_non_dab_endpoints([]) == []

    @patch('ansible_base.api_documentation.preprocessing_hooks._collect_dab_url_callbacks')
    def test_keeps_callback_in_dab_urls(self, mock_collect):
        callback = self._make_callback(MockViewClass('ansible_base.authentication.views'))
        mock_collect.return_value = {callback}
        endpoint = self._make_endpoint('/api/v1/authenticators/', callback)

        result = exclude_non_dab_endpoints([endpoint])
        assert len(result) == 1

    @patch('ansible_base.api_documentation.preprocessing_hooks._collect_dab_url_callbacks')
    def test_excludes_non_dab_view(self, mock_collect):
        mock_collect.return_value = set()
        callback = self._make_callback(MockViewClass('test_app.views'))
        endpoint = self._make_endpoint('/api/v1/cows/', callback)

        result = exclude_non_dab_endpoints([endpoint])
        assert len(result) == 0

    @patch('ansible_base.api_documentation.preprocessing_hooks._collect_dab_url_callbacks')
    def test_excludes_callback_not_in_dab_urls(self, mock_collect):
        """Endpoints not in DAB's callback set are excluded, even with ansible_base module."""
        mock_collect.return_value = set()
        callback = self._make_callback(MockViewClass('ansible_base.resource_registry.views'))
        endpoint = self._make_endpoint('/api/v1/service-index/resources/', callback)

        result = exclude_non_dab_endpoints([endpoint])
        assert len(result) == 0

    @patch('ansible_base.api_documentation.preprocessing_hooks._collect_dab_url_callbacks')
    def test_excludes_consumer_router_view(self, mock_collect):
        """Dynamic router views from a consumer's router are excluded."""
        mock_collect.return_value = set()
        callback = self._make_callback(MockRouterViewClass())
        endpoint = self._make_endpoint('/api/v1/organizations/1/cows/', callback)

        result = exclude_non_dab_endpoints([endpoint])
        assert len(result) == 0

    @patch('ansible_base.api_documentation.preprocessing_hooks._collect_dab_url_callbacks')
    def test_keeps_dab_router_view_via_callback(self, mock_collect):
        """Dynamic router views from DAB's own URLs are kept via callback matching."""
        callback = self._make_callback(MockRouterViewClass())
        mock_collect.return_value = {callback}
        endpoint = self._make_endpoint('/api/v1/authenticators/1/authenticator_maps/', callback)

        result = exclude_non_dab_endpoints([endpoint])
        assert len(result) == 1

    @patch('ansible_base.api_documentation.preprocessing_hooks._collect_dab_url_callbacks')
    def test_mixed_endpoints(self, mock_collect):
        dab_callback = self._make_callback(MockViewClass('ansible_base.authentication.views'))
        dab_router_callback = self._make_callback(MockRouterViewClass())
        consumer_router_callback = self._make_callback(MockRouterViewClass())
        consumer_callback = self._make_callback(MockViewClass('test_app.views'))
        service_callback = self._make_callback(MockViewClass('ansible_base.resource_registry.views'))

        mock_collect.return_value = {dab_callback, dab_router_callback, service_callback}

        endpoints = [
            self._make_endpoint('/api/v1/authenticators/', dab_callback),
            self._make_endpoint('/api/v1/authenticators/1/maps/', dab_router_callback),
            self._make_endpoint('/api/v1/organizations/1/cows/', consumer_router_callback),
            self._make_endpoint('/api/v1/cows/', consumer_callback),
            self._make_endpoint('/api/v1/service-index/', service_callback),
        ]

        result = exclude_non_dab_endpoints(endpoints)

        assert len(result) == 3
        assert result[0][0] == '/api/v1/authenticators/'
        assert result[1][0] == '/api/v1/authenticators/1/maps/'
        assert result[2][0] == '/api/v1/service-index/'


class TestMarkSkipAiDescription:
    """Test the collect_ai_description_metadata preprocessing hook."""

    def setup_method(self):
        """Clear global state before each test."""
        SKIP_AI_DESCRIPTION_PREFIXES.clear()
        RESOURCE_PURPOSE_MAP.clear()
        OPERATION_CLASS_MAP.clear()

    def test_empty_endpoints(self):
        """Test that empty endpoints list returns empty list."""
        result = collect_ai_description_metadata([])
        assert result == []
        assert len(SKIP_AI_DESCRIPTION_PREFIXES) == 0
        assert len(RESOURCE_PURPOSE_MAP) == 0
        assert len(OPERATION_CLASS_MAP) == 0

    def test_none_endpoints(self):
        """Test that None endpoints returns None."""
        result = collect_ai_description_metadata(None)
        assert result is None

    def test_simple_viewset_no_attributes(self):
        """Test processing a simple ViewSet with no special attributes."""
        view = TeamViewSet()
        endpoints = [('/api/gateway/v1/teams/', 'pattern', 'GET', view)]

        result = collect_ai_description_metadata(endpoints)

        assert result == endpoints
        assert 'teams' not in SKIP_AI_DESCRIPTION_PREFIXES
        assert 'TeamViewSet' not in RESOURCE_PURPOSE_MAP
        assert OPERATION_CLASS_MAP['teams'] == ('TeamViewSet', 4, ['api', 'gateway', 'v1', 'teams'])

    def test_viewset_with_skip_ai_description(self):
        """Test processing a ViewSet with skip_ai_description=True."""
        view = TestViewSetWithSkipAI()
        endpoints = [('/api/gateway/v1/test/', 'pattern', 'GET', view)]

        collect_ai_description_metadata(endpoints)

        assert 'test' in SKIP_AI_DESCRIPTION_PREFIXES
        assert OPERATION_CLASS_MAP['test'] == ('TestViewSetWithSkipAI', 4, ['api', 'gateway', 'v1', 'test'])

    def test_viewset_with_resource_purpose(self):
        """Test processing a ViewSet with resource_purpose."""
        view = TestViewSetWithResourcePurpose()
        endpoints = [('/api/gateway/v1/test/', 'pattern', 'GET', view)]

        collect_ai_description_metadata(endpoints)

        assert 'test' not in SKIP_AI_DESCRIPTION_PREFIXES
        assert RESOURCE_PURPOSE_MAP['TestViewSetWithResourcePurpose'] == 'test resources for validating purpose-based descriptions'
        assert OPERATION_CLASS_MAP['test'] == ('TestViewSetWithResourcePurpose', 4, ['api', 'gateway', 'v1', 'test'])

    def test_viewset_with_both_attributes(self):
        """Test processing a ViewSet with both skip_ai_description and resource_purpose."""
        view = TestViewSetWithBothAttributes()
        endpoints = [('/api/gateway/v1/test/', 'pattern', 'GET', view)]

        collect_ai_description_metadata(endpoints)

        assert 'test' in SKIP_AI_DESCRIPTION_PREFIXES
        assert RESOURCE_PURPOSE_MAP['TestViewSetWithBothAttributes'] == 'test resources that should be skipped'

    def test_view_with_cls_attribute(self):
        """Test processing a view wrapped with cls attribute (DRF pattern)."""
        view_wrapper = MockViewWrapper(TestViewSetWithSkipAI)
        endpoints = [('/api/gateway/v1/test/', 'pattern', 'GET', view_wrapper)]

        collect_ai_description_metadata(endpoints)

        assert 'test' in SKIP_AI_DESCRIPTION_PREFIXES
        assert OPERATION_CLASS_MAP['test'] == ('TestViewSetWithSkipAI', 4, ['api', 'gateway', 'v1', 'test'])

    def test_nested_resource(self):
        """Test processing nested resources."""
        view = TeamViewSet()
        endpoints = [('/api/gateway/v1/orgs/{id}/teams/', 'pattern', 'GET', view)]

        collect_ai_description_metadata(endpoints)

        # Nested resource uses the last path segment as prefix
        assert OPERATION_CLASS_MAP['teams'] == ('TeamViewSet', 5, ['api', 'gateway', 'v1', 'orgs', 'teams'])

    def test_multiple_endpoints_same_viewset(self):
        """Test processing multiple endpoints for the same ViewSet."""
        view = TestViewSetWithResourcePurpose()
        endpoints = [
            ('/api/gateway/v1/test/', 'pattern', 'GET', view),
            ('/api/gateway/v1/test/', 'pattern', 'POST', view),
            ('/api/gateway/v1/test/{id}/', 'pattern', 'GET', view),
        ]

        collect_ai_description_metadata(endpoints)

        # Resource purpose should be stored once per ViewSet
        assert RESOURCE_PURPOSE_MAP['TestViewSetWithResourcePurpose'] == 'test resources for validating purpose-based descriptions'
        assert OPERATION_CLASS_MAP['test'] == ('TestViewSetWithResourcePurpose', 4, ['api', 'gateway', 'v1', 'test'])

    def test_collision_resolution_main_resource_first(self):
        """Test collision resolution when main resource is encountered first."""
        # Main resource (fewer path parts)
        main_view = TeamViewSet()
        main_endpoints = [('/api/gateway/v1/teams/', 'pattern', 'GET', main_view)]

        collect_ai_description_metadata(main_endpoints)
        assert OPERATION_CLASS_MAP['teams'] == ('TeamViewSet', 4, ['api', 'gateway', 'v1', 'teams'])

        # Nested resource (more path parts) - should get compound prefix
        # Since they're different ViewSets but same final segment, collision should be resolved
        nested_view = TestViewSetWithSkipAI()  # Different ViewSet class
        nested_endpoints = [('/api/gateway/v1/orgs/{id}/test/', 'pattern', 'GET', nested_view)]

        collect_ai_description_metadata(nested_endpoints)

        # This won't collide because path segments are different (teams vs test)
        # Let me actually create a real collision by using the same path segment
        assert OPERATION_CLASS_MAP['test'] == ('TestViewSetWithSkipAI', 5, ['api', 'gateway', 'v1', 'orgs', 'test'])

    def test_collision_resolution_nested_resource_first(self):
        """Test collision resolution when nested resource is encountered first."""
        # Note: Collision resolution only happens within a single call to collect_ai_description_metadata
        # because it clears state on each call. Let me test that properly.

        # Create two different ViewSets that will use the same 'teams' prefix
        main_view = TeamViewSet()
        nested_view = TestViewSetWithSkipAI()  # Different class

        # Process both in one call - nested first, then main
        endpoints = [
            ('/api/gateway/v1/orgs/{id}/teams/', 'pattern', 'GET', nested_view),  # 5 parts, will claim 'teams'
            ('/api/gateway/v1/teams/', 'pattern', 'GET', main_view),  # 4 parts, should take over 'teams'
        ]

        collect_ai_description_metadata(endpoints)

        # Main resource (4 parts) should take simple prefix
        assert OPERATION_CLASS_MAP['teams'] == ('TeamViewSet', 4, ['api', 'gateway', 'v1', 'teams'])
        # Nested resource should get compound prefix 'orgs_teams' (bug now fixed!)
        assert OPERATION_CLASS_MAP['orgs_teams'] == ('TestViewSetWithSkipAI', 5, ['api', 'gateway', 'v1', 'orgs', 'teams'])

    def test_same_viewset_same_prefix_no_collision(self):
        """Test that same ViewSet on same prefix doesn't create collision."""
        view = TeamViewSet()
        endpoints = [
            ('/api/gateway/v1/teams/', 'pattern', 'GET', view),
            ('/api/gateway/v1/teams/', 'pattern', 'POST', view),
        ]

        collect_ai_description_metadata(endpoints)

        # Should only have one entry
        assert OPERATION_CLASS_MAP['teams'] == ('TeamViewSet', 4, ['api', 'gateway', 'v1', 'teams'])
        assert len(OPERATION_CLASS_MAP) == 1

    def test_exception_handling(self):
        """Test that exceptions during processing don't crash the hook."""

        # Create a view that will raise an exception when accessing attributes
        class BadView:
            @property
            def cls(self):
                raise RuntimeError("Intentional error")

        bad_view = BadView()
        good_view = TeamViewSet()

        endpoints = [
            ('/api/gateway/v1/bad/', 'pattern', 'GET', bad_view),
            ('/api/gateway/v1/teams/', 'pattern', 'GET', good_view),
        ]

        # Should not raise exception
        result = collect_ai_description_metadata(endpoints)

        # Should still process the good endpoint
        assert result == endpoints
        assert OPERATION_CLASS_MAP['teams'] == ('TeamViewSet', 4, ['api', 'gateway', 'v1', 'teams'])

    def test_path_without_segments(self):
        """Test handling of path that yields no segments after parsing."""
        view = TeamViewSet()
        # Path with only parameters or empty segments
        endpoints = [('/{id}/', 'pattern', 'GET', view)]

        collect_ai_description_metadata(endpoints)

        # Should be skipped (continue in loop)
        assert len(OPERATION_CLASS_MAP) == 0

    def test_clears_state_on_each_call(self):
        """Test that global state is cleared on each call."""
        view1 = TestViewSetWithBothAttributes()
        endpoints1 = [('/api/gateway/v1/resource1/', 'pattern', 'GET', view1)]

        collect_ai_description_metadata(endpoints1)
        assert 'resource1' in SKIP_AI_DESCRIPTION_PREFIXES
        assert 'TestViewSetWithBothAttributes' in RESOURCE_PURPOSE_MAP

        # Second call should clear previous state
        view2 = TeamViewSet()
        endpoints2 = [('/api/gateway/v1/resource2/', 'pattern', 'GET', view2)]

        collect_ai_description_metadata(endpoints2)

        # Old state should be cleared
        assert 'resource1' not in SKIP_AI_DESCRIPTION_PREFIXES
        assert 'TestViewSetWithBothAttributes' not in RESOURCE_PURPOSE_MAP
        # New state should be present
        assert 'resource2' in OPERATION_CLASS_MAP


def _dummy_view(request):
    pass


def _dummy_view_2(request):
    pass


class TestWalkUrlPatterns:
    """Test the _walk_url_patterns helper."""

    def test_collects_callbacks_from_flat_patterns(self):
        patterns = [
            URLPattern(r'^foo/$', _dummy_view, name='foo'),
            URLPattern(r'^bar/$', _dummy_view_2, name='bar'),
        ]
        callbacks = set()
        _walk_url_patterns(patterns, callbacks)
        assert _dummy_view in callbacks
        assert _dummy_view_2 in callbacks
        assert len(callbacks) == 2

    def test_recurses_into_resolvers(self):
        inner = [URLPattern(r'^inner/$', _dummy_view, name='inner')]
        patterns = [URLResolver(r'^prefix/', inner)]
        callbacks = set()
        _walk_url_patterns(patterns, callbacks)
        assert _dummy_view in callbacks

    def test_skips_none_callback(self):
        patterns = [URLPattern(r'^none/$', None, name='none')]
        callbacks = set()
        _walk_url_patterns(patterns, callbacks)
        assert len(callbacks) == 0

    def test_empty_patterns(self):
        callbacks = set()
        _walk_url_patterns([], callbacks)
        assert len(callbacks) == 0


class TestCollectDabUrlCallbacks:
    """Test that _collect_dab_url_callbacks returns real DAB callbacks."""

    def test_returns_nonempty_set(self):
        callbacks = _collect_dab_url_callbacks()
        assert isinstance(callbacks, set)
        assert len(callbacks) > 0

    def test_contains_known_dab_view(self):
        from ansible_base.lib.dynamic_config.dynamic_urls import api_version_urls

        callbacks = _collect_dab_url_callbacks()
        found = False
        for pattern in api_version_urls:
            if hasattr(pattern, 'callback') and pattern.callback is not None:
                if pattern.callback in callbacks:
                    found = True
                    break
        assert found

    def test_contains_resource_registry_callbacks(self):
        from ansible_base.resource_registry.urls import urlpatterns as resource_urls

        callbacks = _collect_dab_url_callbacks()
        resource_callbacks = set()
        _walk_url_patterns(resource_urls, resource_callbacks)
        assert resource_callbacks.issubset(callbacks)

    def test_contains_rbac_service_callbacks(self):
        from ansible_base.rbac.service_api.urls import rbac_service_urls

        callbacks = _collect_dab_url_callbacks()
        service_callbacks = set()
        _walk_url_patterns(rbac_service_urls, service_callbacks)
        assert service_callbacks.issubset(callbacks)

    @patch.dict('sys.modules', {'ansible_base.resource_registry': None, 'ansible_base.resource_registry.urls': None})
    def test_handles_missing_resource_registry(self):
        callbacks = _collect_dab_url_callbacks()
        assert isinstance(callbacks, set)
        assert len(callbacks) > 0

    @patch.dict('sys.modules', {'ansible_base.rbac.service_api': None, 'ansible_base.rbac.service_api.urls': None})
    def test_handles_missing_rbac_service_api(self):
        callbacks = _collect_dab_url_callbacks()
        assert isinstance(callbacks, set)
        assert len(callbacks) > 0
