from rest_framework import generics, filters
from rest_framework.permissions import IsAdminUser
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from django.core.cache import cache
from django_filters.rest_framework import DjangoFilterBackend

from .models import Payment, IdempotencyRecord
from .serializer import PaymentSerializer, PaymentCreateSerializer
from .filters import PaymentFilter
import calendar
from rest_framework.views import APIView
from django.db.models import Count, Sum, Q
from rest_framework import status

import hashlib
import json
from django.db import transaction, DatabaseError, IntegrityError

import logging
from rest_framework import serializers

logger = logging.getLogger(__name__)


class PaymentPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 50


class PaymentView(generics.ListCreateAPIView):
    permission_classes = [IsAdminUser]

    queryset = Payment.objects.select_related("member")

    filter_backends = [
        filters.SearchFilter,
        DjangoFilterBackend,
    ]

    search_fields = [
        "member__name",
        "member__phone",
        "member__member_id",
    ]

    filterset_class = PaymentFilter
    pagination_class = PaymentPagination

    def get_serializer_class(self):
        if self.request.method == "POST":
            return PaymentCreateSerializer

        return PaymentSerializer

    def list(self, request, *args, **kwargs):
        query_string = request.META.get("QUERY_STRING", "")

        version = cache.get(
            "payment_cache_version",
            1,
        )

        cache_key = f"payment_list_{version}_{query_string}"

        cached_data = cache.get(cache_key)

        if cached_data is not None:
            return Response(cached_data)

        response = super().list(request, *args, **kwargs)

        if response.status_code == 200:
            cache.set(
                cache_key,
                response.data,
                timeout=60 * 5,
            )

        return response


class PaymentCurdView(generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAdminUser]

    queryset = Payment.objects.select_related("member")

    def get_serializer_class(self):
        if self.request.method in ["PUT", "PATCH"]:
            return PaymentCreateSerializer

        return PaymentSerializer

    def retrieve(self, request, *args, **kwargs):
        payment_id = kwargs.get("pk")

        version = cache.get(
            "payment_cache_version",
            1,
        )

        cache_key = f"payment_detail_{version}_{payment_id}"

        cached_data = cache.get(cache_key)

        if cached_data is not None:
            return Response(cached_data)

        response = super().retrieve(request, *args, **kwargs)

        if response.status_code == 200:
            cache.set(
                cache_key,
                response.data,
                timeout=60 * 5,
            )

        return response

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()

        member = instance.member

        if member.payment_due_date:
            member.payment_due_date = previous_month(member.payment_due_date)
            member.save(update_fields=["payment_due_date"])

        instance.delete()

        return Response(status=204)


def previous_month(date):

    year = date.year
    if date.month == 1:
        month = 12
    else:
        month = date.month - 1

    if month == 12:

        year -= 1
    print(month)
    print(year)

    last_day = calendar.monthrange(year, month)[1]
    print(last_day)

    day = min(date.day, last_day)
    print(day)

    return date.replace(year=year, month=month, day=day)


class SummaryPaymentView(APIView):
    permission_classes = [IsAdminUser]
    filterset_class = PaymentFilter

    def get(self, request):
        query_set = Payment.objects.all()
        filterset = self.filterset_class(
            request.query_params, queryset=query_set, request=request
        )
        if not filterset.is_valid():
            return Response(
                {
                    "please enter valid filter",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        query_set = filterset.qs
        return Response(
            query_set.aggregate(
                sum_payment=Sum("amount"),
                total_payment=Count("id", filter=Q(status="PAID")),
            )
        )


class CustomoePaymentView(APIView):
    permission_classes = [IsAdminUser]

    def post(self, request):
        idempotency_key = request.headers.get("Idempotency-Key")
        if not idempotency_key:
            return Response(
                {"error": "Please provide idempotency_key in header"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            member_id = request.data["member_id"]
            amount = request.data["amount"]
            billing_period = request.data["payment_date"]
        except KeyError:
            return Response(
                {
                    "error": "Please cheak, You must provide member_id,amount,payment_date",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        request_hash = self._generate_hash(
            key=idempotency_key,
            member_id=member_id,
            amount=amount,
            billing_period=billing_period,
        )
        try:
            return self._recheak(
                idempotency_key=idempotency_key,
                member_id=member_id,
                request_hash=request_hash,
            )
        except IdempotencyRecord.DoesNotExist:
            try:
                idempotency_instance = IdempotencyRecord.objects.create(
                    key=idempotency_key, request_hash=request_hash, member_id=member_id
                )
            except IntegrityError:
                try:
                    return self._recheak(
                        idempotency_key=idempotency_key,
                        member_id=member_id,
                        request_hash=request_hash,
                    )
                except IdempotencyRecord.DoesNotExist:
                    raise

        return self._create_record(idempotency_instance)

    def _recheak(self, idempotency_key, member_id, request_hash):
        with transaction.atomic():
            idempotency_key_instance = (
                IdempotencyRecord.objects.select_for_update().get(
                    key=idempotency_key, member_id=member_id
                )
            )
            if idempotency_key_instance.request_hash != request_hash:
                return Response(
                    {
                        "error": "This idempotency key was used with a different request."
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            if idempotency_key_instance.status == IdempotencyRecord.StatusChoices.FAIL:

                return self._create_record(idempotency_key_instance)

            return Response(
                {
                    "response": idempotency_key_instance.response,
                    "status": idempotency_key_instance.status,
                }
            )

    def _create_record(self, idempotency_instance: object):
        try:
            with transaction.atomic():

                serializer = PaymentCreateSerializer(data=self.request.data)
                serializer.is_valid(raise_exception=True)
                serializer.save()
                idempotency_instance.response = serializer.data
                idempotency_instance.status = IdempotencyRecord.StatusChoices.DONE
                idempotency_instance.save(update_fields=["response", "status"])
                return Response(
                    {"status": "Traansaction Done", "response": serializer.data}
                )
        except DatabaseError:
            logger.exception("Database error while processing payment")

            idempotency_instance.status = IdempotencyRecord.StatusChoices.FAIL
            idempotency_instance.response = {
                "error": "PAYMENT_PROCESSING_ERROR",
                "message": "We couldn't process your payment. Please retry.",
            }
            idempotency_instance.save(update_fields=["status", "response"])

            return Response(
                {
                    "error": "PAYMENT_PROCESSING_ERROR",
                    "message": "We couldn't process your payment. Please retry.",
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        except serializers.ValidationError:
            return Response(
                {"error": "Please recheak your provided data"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except Exception:
            logger.exception("Unexpected error while processing payment")

            idempotency_instance.status = IdempotencyRecord.StatusChoices.FAIL
            idempotency_instance.response = {
                "error": "INTERNAL_ERROR",
                "message": "An unexpected error occurred.",
            }
            idempotency_instance.save(update_fields=["status", "response"])

            return Response(
                {
                    "error": "INTERNAL_ERROR",
                    "message": "An unexpected error occurred.",
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    def _generate_hash(key, member_id, amount, billing_period):
        payload = {
            "key": key,
            "member_id": member_id,
            "amount": str(amount),
            "billing_period": billing_period,
        }

        canonical_data = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(
            canonical_data.encode("utf-8"),
        ).hexdigest()
