"""
Unit tests for upload_cluster_template_to_s3 version pinning
"""
import os
import sys
import unittest
from unittest.mock import patch, Mock

sys.modules['cfnresponse'] = Mock()

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from botocore.exceptions import ClientError

from lambda_function import empty_versioned_bucket, on_delete, upload_cluster_template_to_s3


class TestUploadClusterTemplateToS3(unittest.TestCase):

    @patch.dict(os.environ, {'CLUSTER_TEMPLATE_BUCKET_NAME': 'test-bucket'})
    @patch('lambda_function.boto3.client')
    def test_returns_url_pinned_to_uploaded_version(self, mock_client):
        mock_client.return_value.put_object.return_value = {'VersionId': 'abc.123'}

        url = upload_cluster_template_to_s3('yaml-body')

        self.assertEqual(
            url,
            'https://test-bucket.s3.amazonaws.com/hyperpod-cluster-template.yaml?versionId=abc.123',
        )

    @patch.dict(os.environ, {'CLUSTER_TEMPLATE_BUCKET_NAME': 'test-bucket'})
    @patch('lambda_function.boto3.client')
    def test_version_id_is_url_encoded(self, mock_client):
        mock_client.return_value.put_object.return_value = {'VersionId': 'a+b/c'}

        url = upload_cluster_template_to_s3('yaml-body')

        self.assertTrue(url.endswith('?versionId=a%2Bb%2Fc'))

    @patch.dict(os.environ, {'CLUSTER_TEMPLATE_BUCKET_NAME': 'test-bucket'})
    @patch('lambda_function.boto3.client')
    def test_fails_when_bucket_is_unversioned(self, mock_client):
        mock_client.return_value.put_object.return_value = {}

        with self.assertRaises(RuntimeError):
            upload_cluster_template_to_s3('yaml-body')

    @patch.dict(os.environ, {'CLUSTER_TEMPLATE_BUCKET_NAME': 'test-bucket'})
    @patch('lambda_function.boto3.client')
    def test_fails_when_version_id_is_null_string(self, mock_client):
        mock_client.return_value.put_object.return_value = {'VersionId': 'null'}

        with self.assertRaises(RuntimeError):
            upload_cluster_template_to_s3('yaml-body')


class TestEmptyVersionedBucket(unittest.TestCase):

    def test_deletes_every_version_and_delete_marker_in_the_bucket(self):
        s3 = Mock()
        s3.get_paginator.return_value.paginate.return_value = [{
            'Versions': [
                {'Key': 'hyperpod-cluster-template.yaml', 'VersionId': 'v1'},
                {'Key': 'other.yaml', 'VersionId': 'v9'},
            ],
            'DeleteMarkers': [{'Key': 'hyperpod-cluster-template.yaml', 'VersionId': 'm1'}],
        }]
        s3.delete_objects.return_value = {}

        empty_versioned_bucket(s3, 'test-bucket')

        s3.get_paginator.return_value.paginate.assert_called_once_with(Bucket='test-bucket')
        s3.delete_objects.assert_called_once_with(Bucket='test-bucket', Delete={
            'Objects': [
                {'Key': 'hyperpod-cluster-template.yaml', 'VersionId': 'v1'},
                {'Key': 'other.yaml', 'VersionId': 'v9'},
                {'Key': 'hyperpod-cluster-template.yaml', 'VersionId': 'm1'},
            ],
            'Quiet': True,
        })

    def test_does_nothing_when_the_bucket_is_empty(self):
        s3 = Mock()
        s3.get_paginator.return_value.paginate.return_value = [{}]

        empty_versioned_bucket(s3, 'test-bucket')

        s3.delete_objects.assert_not_called()

    def test_does_nothing_when_the_bucket_is_already_gone(self):
        s3 = Mock()
        s3.get_paginator.return_value.paginate.side_effect = ClientError(
            {'Error': {'Code': 'NoSuchBucket'}}, 'ListObjectVersions')

        empty_versioned_bucket(s3, 'test-bucket')

        s3.delete_objects.assert_not_called()

    def test_raises_when_listing_fails(self):
        s3 = Mock()
        s3.get_paginator.return_value.paginate.side_effect = ClientError(
            {'Error': {'Code': 'AccessDenied'}}, 'ListObjectVersions')

        with self.assertRaises(ClientError):
            empty_versioned_bucket(s3, 'test-bucket')

    def test_raises_when_some_versions_are_not_deleted(self):
        s3 = Mock()
        s3.get_paginator.return_value.paginate.return_value = [{
            'Versions': [{'Key': 'hyperpod-cluster-template.yaml', 'VersionId': 'v1'}],
        }]
        s3.delete_objects.return_value = {'Errors': [{'Key': 'hyperpod-cluster-template.yaml', 'Code': 'AccessDenied'}]}

        with self.assertRaises(RuntimeError):
            empty_versioned_bucket(s3, 'test-bucket')


class TestOnDelete(unittest.TestCase):

    env = {
        'S3_BUCKET_NAME': 'lifecycle-bucket',
        'CLUSTER_TEMPLATE_BUCKET_NAME': 'template-bucket',
        'ORCHESTRATOR_TYPE': 'SLURM',
        'ON_CREATE_PATH': 'scripts/on_create.sh',
    }

    @patch.dict(os.environ, env)
    @patch('lambda_function.boto3.client')
    def test_empties_the_template_bucket_and_plain_deletes_lifecycle_bucket_keys(self, mock_client):
        s3 = mock_client.return_value
        s3.get_paginator.return_value.paginate.return_value = [{
            'Versions': [{'Key': 'hyperpod-cluster-template.yaml', 'VersionId': 'v1'}],
        }]
        s3.delete_objects.return_value = {}

        on_delete({})

        s3.get_paginator.return_value.paginate.assert_called_once_with(Bucket='template-bucket')
        s3.delete_objects.assert_called_once()
        self.assertEqual(s3.delete_objects.call_args.kwargs['Bucket'], 'template-bucket')
        s3.delete_object.assert_any_call(Bucket='lifecycle-bucket', Key='hyperpod-cluster-template.yaml')
        s3.delete_object.assert_any_call(Bucket='lifecycle-bucket', Key='scripts/provisioning_parameters.json')

    @patch.dict(os.environ, env)
    @patch('lambda_function.boto3.client')
    def test_fails_the_delete_when_the_template_bucket_cannot_be_emptied(self, mock_client):
        s3 = mock_client.return_value
        s3.get_paginator.return_value.paginate.side_effect = ClientError(
            {'Error': {'Code': 'AccessDenied'}}, 'ListObjectVersions')

        with self.assertRaises(ClientError):
            on_delete({})


if __name__ == '__main__':
    unittest.main()
