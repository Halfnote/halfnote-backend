"""
Halfnote Music URL Configuration
URL patterns that match the frontend API expectations
"""

from django.urls import path
from . import views

urlpatterns = [
    # Search and discovery
    path('search/', views.search, name='search'),
    path('genres/', views.genres, name='genres'),
    path('recently-viewed/', views.recently_viewed, name='recently-viewed'),

    # Artists
    path('artists/search/', views.search_artists, name='artist-search'),
    path('artists/<str:discogs_id>/', views.artist_detail, name='artist-detail'),
    path('artists/<str:discogs_id>/follow/', views.follow_artist, name='artist-follow'),

    # Albums and reviews
    path('albums/<str:discogs_id>/', views.album_detail, name='album-detail'),
    path('albums/<str:discogs_id>/review/', views.create_review, name='create-review'),
    
    # Review management
    path('reviews/<int:review_id>/', views.review_detail, name='review-detail'),
    path('reviews/<int:review_id>/like/', views.review_like, name='review-like'),
    path('reviews/<int:review_id>/likes/', views.review_likes, name='review-likes'),
    path('reviews/<int:review_id>/pin/', views.pin_review, name='pin-review'),
    path('reviews/<int:review_id>/comments/', views.review_comments, name='review-comments'),
    
    # Comments
    path('comments/<int:comment_id>/', views.comment_detail, name='comment-detail'),
    
    # Activity and social
    path('feed/', views.feed, name='feed'),
    path('discover/', views.discover, name='discover'),
    path('crate/', views.crate, name='crate'),
    path('onboarding/albums/', views.onboarding_albums, name='onboarding-albums'),
    path('activity/', views.activity_feed, name='activity-feed'),
    path('activity/<int:activity_id>/delete/', views.delete_activity, name='delete-activity'),
    
    # Lists
    path('lists/', views.lists_view, name='lists'),
    path('lists/<int:list_id>/', views.list_detail, name='list-detail'),
    path('lists/<int:list_id>/likes/', views.list_likes, name='list-likes'),
    path('users/<str:username>/lists/', views.user_lists, name='user-lists'),
]