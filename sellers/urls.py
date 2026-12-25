from django.urls import path
from .pickup_views import (
    AdminSellerPickupDetailView, AdminSellerPickupListView, PickupOptionsView, PickupSettingsView,
)
from .views import (
    GrowerDashboardView, SellerStoreView, SellerProfileListView,
    CheckSellerApprovalView, CheckEmailAllowedView, AllowedSellerListCreateView, AllowedSellerDestroyView,
    PlatformStatsView, FeaturedCuratorView,
    SellerPromotionView, AdminSellerProfileEditView, BankDetailsView,
    
    SellerPickupAddressView, SellerPickupOTPView,
    SellerBlackoutListCreateView, SellerBlackoutDestroyView, SellerDeliveryRegionsView,
    SellerDeliveryRegionsAdminView, SellerShippingRatesView, SellerShippingRatesAdminView, SellerShippingRatesListView, ShippingDefaultRatesView,
)

urlpatterns = [
    path('dashboard/', GrowerDashboardView.as_view(), name='grower_dashboard'),
    path('store/<slug:slug>/', SellerStoreView.as_view(), name='seller_store'),

    # Main seller list — supports ?featured=true to filter by is_featured, ordered by sort_order
    path('', SellerProfileListView.as_view(), name='seller_list'),
    path('profiles/', SellerProfileListView.as_view(), name='seller_profiles_list'),

    path('bank-details/', BankDetailsView.as_view(), name='bank_details'),
    path('self-pickup/options/', PickupOptionsView.as_view(), name='self_pickup_options'),
    path('self-pickup/settings/', PickupSettingsView.as_view(), name='self_pickup_settings'),
    path('self-pickup/sellers/', AdminSellerPickupListView.as_view(), name='self_pickup_sellers'),
    path('self-pickup/sellers/<int:pk>/', AdminSellerPickupDetailView.as_view(), name='self_pickup_seller'),
    path('pickup-address/', SellerPickupAddressView.as_view(), name='seller_pickup_address'),
    path('pickup-address/register/', SellerPickupAddressView.as_view(), name='seller_pickup_register'),
    path('pickup-address/otp/', SellerPickupOTPView.as_view(), name='seller_pickup_otp'),
    path('blackouts/', SellerBlackoutListCreateView.as_view(), name='seller_blackouts'),
    path('blackouts/<int:pk>/', SellerBlackoutDestroyView.as_view(), name='seller_blackout_delete'),
    path('delivery-regions/', SellerDeliveryRegionsView.as_view(), name='seller_delivery_regions'),
    path('check-approval/', CheckSellerApprovalView.as_view(), name='check_seller_approval'),
    path('check-email/', CheckEmailAllowedView.as_view(), name='check_email_allowed'),
    path('platform-stats/', PlatformStatsView.as_view(), name='platform_stats'),
    path('featured-curator/', FeaturedCuratorView.as_view(), name='featured-curator'),

    # Admin: seller promotion control
    path('profiles/<int:pk>/promote/', SellerPromotionView.as_view(), name='seller_promote'),
    path('profiles/<int:pk>/admin-edit/', AdminSellerProfileEditView.as_view(), name='admin_seller_edit'),
    path('profiles/<int:pk>/delivery-regions/', SellerDeliveryRegionsAdminView.as_view(), name='admin_seller_delivery_regions'),
    path('shipping-rates/', SellerShippingRatesView.as_view(), name='seller_shipping_rates'),
    path('shipping-rates/defaults/', ShippingDefaultRatesView.as_view(), name='shipping_default_rates'),
    path('shipping-rates/all/', SellerShippingRatesListView.as_view(), name='admin_shipping_rates_list'),
    path('profiles/<int:pk>/shipping-rates/', SellerShippingRatesAdminView.as_view(), name='admin_seller_shipping_rates'),
    path('profiles/admin/allowed/', AllowedSellerListCreateView.as_view(), name='admin_allowed_list'),
    path('profiles/admin/allowed/<int:pk>/', AllowedSellerDestroyView.as_view(), name='admin_allowed_delete'),

]
