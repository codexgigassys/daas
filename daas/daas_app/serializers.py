from rest_framework import serializers
from drf_dynamic_fields import DynamicFieldsMixin

from .models import Sample, Result


class ResultSerializer(DynamicFieldsMixin, serializers.ModelSerializer):
    # fixme: add URL to download compressed code

    class Meta:
        model = Result
        fields = (
            "timeout",
            "elapsed_time",
            "exit_status",
            "status",
            "decompiler",
            "processed_on",
            "version",
        )


class SampleSerializer(DynamicFieldsMixin, serializers.ModelSerializer):
    result = ResultSerializer(read_only=True)
    decompiled = serializers.ReadOnlyField()
    status = serializers.SerializerMethodField()

    class Meta:
        model = Sample
        fields = (
            "id",
            "md5",
            "sha1",
            "sha2",
            "file_name",
            "size",
            "uploaded_on",
            "file_type",
            "storage_file_id",
            "result",
            "decompiled",
            "status",
        )

    def get_status(self, obj):
        """Return the SampleStatus enum name as a string."""
        status_enum = obj.status
        return status_enum.name if hasattr(status_enum, "name") else str(status_enum)
